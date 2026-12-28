"""Private MAX contacts waiting for a workspace. No message content is stored here."""
import secrets
import time

import configuration
import core
import dialog_state
import spaces

PAGE_SIZE = 8
BACK = ("← Без пространства", "m:unassigned")
STALE = "Список изменился. Откройте его заново."


def _assigned():
    root = spaces.root()
    main = root.adapters["max"]
    ids = set(spaces.global_admin_ids())
    if not spaces.management_only():
        ids.update(main.allowed or ())
    ids.update(r["owner"] for r in root.db.execute("SELECT owner FROM workspaces WHERE owner IS NOT NULL"))
    for space in spaces.OPEN.values():
        ids.update(space.memory["ADAPTERS"]["max"].allowed or ())
    return ids


def _label(value):
    return " ".join(str(value or "").split())[:80]


def remember(adapter, user):
    """Use a separate request status so the regular approval buttons cannot grant root access."""
    uid = str(user.get("user_id", ""))
    if (not spaces.in_management_only() or adapter is not spaces.root().adapters["max"]
            or user.get("is_bot") or not configuration.user_id(uid) or not core.requests_enabled(adapter)
            or uid in _assigned()):
        return
    name = _label(user.get("name") or user.get("first_name"))
    username = _label(user.get("username"))
    db = spaces.root().db
    db.execute("""INSERT INTO requests(platform,uid,name,username,status,created)
                  VALUES('max',?,?,?,'unassigned',?)
                  ON CONFLICT(platform,uid) DO UPDATE SET
                    name=COALESCE(NULLIF(excluded.name,''),requests.name),
                    username=COALESCE(NULLIF(excluded.username,''),requests.username),
                    status='unassigned', created=excluded.created
                  WHERE requests.status!='rejected' OR requests.created<?""",
               (uid, name, username, time.time(), time.time() - core.REQ_TTL))
    db.commit()


def _contacts():
    assigned = _assigned()
    rows = spaces.root().db.execute("""SELECT uid,name,username FROM requests
        WHERE platform='max' AND status IN ('pending','unassigned') ORDER BY created DESC, uid""")
    return {r["uid"]: (_label(r["name"]), _label(r["username"])) for r in rows
            if configuration.user_id(r["uid"]) and r["uid"] not in assigned}


def _teams():
    teams = {}
    if not spaces.management_only():
        teams[0] = spaces.root().name
    for row in spaces.root().db.execute("SELECT id,name FROM workspaces WHERE state='ready' ORDER BY id"):
        if row["id"] in spaces.OPEN:
            teams[row["id"]] = row["name"]
    return teams


def _page(items, number, prefix, button):
    page = min(number, max(0, (len(items) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    rows = [[button(key, value)] for key, value in list(items.items())[start:start + PAGE_SIZE]]
    nav = []
    if page:
        nav.append(("← Назад", f"{prefix}:{page - 1}"))
    if start + PAGE_SIZE < len(items):
        nav.append(("Далее →", f"{prefix}:{page + 1}"))
    if nav:
        rows.append(nav)
    return rows


def _confirmations():
    return dialog_state.PendingMap(spaces.root().db, "assign_contact")


def cancel(uid):
    _confirmations().pop(("max", uid), None)


async def menu(adapter, uid, args):
    if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
        return "⛔ Назначать команду может только главный администратор.", None
    pending = _confirmations().pop(("max", uid), None)
    contacts = _contacts()
    if not args or (len(args) == 1 and _number(args[0])):
        rows = _page(contacts, int(args[0]) if args else 0, "m:unassigned",
                     lambda person, data: (f"{(data[0] or data[1] or 'Без имени')[:35]} · {person}",
                                           f"m:unassigned:pick:{person}:0"))
        rows.append([("← Команды и люди", "m:spaces")])
        return ("👤 Без пространства\nВыберите человека." if contacts else "Нет людей без пространства."), rows

    teams = _teams()
    if len(args) == 2 and args[0] == "confirm":
        if not pending or pending["token"] != args[1]:
            return STALE, [[BACK]]
        person, sid = pending["person"], pending["sid"]
        if person not in contacts or teams.get(sid) != pending["team"]:
            return STALE, [[BACK]]
        if spaces.update_in_progress():
            return "Идёт обновление. Повторите назначение позже.", [[BACK]]
        return await _assign(person, contacts[person], sid, teams[sid])

    if len(args) != 3 or args[1] not in contacts or not _number(args[2]):
        return STALE, [[BACK]]
    action, person, number = args
    name, username = contacts[person]
    who = core._who(name, username, person)
    if action == "pick":
        rows = _page(teams, int(number), f"m:unassigned:pick:{person}",
                     lambda sid, label: (f"{label[:40]} · №{sid}", f"m:unassigned:choose:{person}:{sid}"))
        if not teams:
            rows.append([("➕ Создать пространство", "m:space_add")])
        rows.append([BACK])
        return who + ("\nВыберите пространство." if teams else "\nСначала создайте рабочее пространство."), rows
    sid = int(number)
    if action != "choose" or sid not in teams:
        return STALE, [[BACK]]
    token = secrets.token_urlsafe(12)
    _confirmations()[("max", uid)] = {"token": token, "person": person, "sid": sid, "team": teams[sid]}
    return (f"Добавить {who} как участника в «{teams[sid]}» (№{sid})?",
            [[("✅ Добавить", f"m:unassigned:confirm:{token}")], [("Отмена", "m:unassigned")]])


def _number(value):
    return 0 < len(value) <= 9 and value.isascii() and value.isdigit()


async def _assign(person, contact, sid, team):
    # Check and commit membership before the first await, including for concurrent admin callbacks.
    root = spaces.root()
    space = spaces.OPEN[sid] if sid else None
    local = space.memory["ADAPTERS"]["max"] if space else root.adapters["max"]
    with spaces.enter(space):
        core._add_person(local, person, contact[0] or contact[1] or person, "member")
    root.db.execute("DELETE FROM requests WHERE platform='max' AND uid=?", (person,))
    spaces.select_for_user(person, sid)
    text = f"Участник добавлен в «{team}»."
    try:
        await local.send_menu(person, f"Вы добавлены в пространство «{team}». Отправьте материал с подписью.", None)
    except Exception:
        text += " Не удалось доставить приветствие."
    return text, [[("👥 Люди", f"w:{sid}:m:people")], [BACK]]
