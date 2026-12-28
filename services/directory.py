"""One menu per global admin, with short, single-use callbacks bound to the displayed choices."""
import secrets

import core
import spaces
from services import unassigned

BACK = ("← Команды и люди", "m:spaces")
STALE = ("Список изменился или кнопка устарела. Откройте раздел заново.", [[BACK]])
SIZE = 7


def screen(uid, text, rows):
    token = secrets.token_urlsafe(9)
    actions: dict[str, list] = {}

    def button(label, action):
        if isinstance(action, str):
            return label, action
        payload = f"m:directory:{token}:{len(actions)}"
        actions[payload] = action
        return label, payload

    buttons = [[button(*choice) for choice in row] for row in rows]
    spaces.settings_state()[("max", str(uid))] = {"directory": actions}
    return text, buttons


def page(items, number, action):
    last = max(0, (len(items) - 1) // SIZE)
    number = min(number, last)
    nav = []
    if number:
        nav.append(("← Назад", [*action, number - 1]))
    if number < last:
        nav.append(("Далее →", [*action, number + 1]))
    return items[number * SIZE:(number + 1) * SIZE], ([nav] if nav else [])


def teams(uid, title, items, action, number, back):
    part, nav = page(list(items.items()), number, action)
    rows = [[(f"{name[:42]} · №{sid}", [*action, 0, sid])] for sid, name in part]
    if not rows:
        title += "\nНет подходящих пространств."
    return screen(uid, title, rows + nav + [[back]])


def prompt(adapter, uid, kind):
    spaces.select_for_user(uid, 0)
    spaces.settings_state()[("max", str(uid))] = {"waiting": True, "directory_input": kind}
    text = "Пришлите имя, @имя или ID пользователя MAX." if kind == "search" else "Пришлите название пространства одной строкой, до 80 знаков."
    return text, core.input_rows(adapter, uid)


async def receive(adapter, uid, text, kind):
    from services import contacts, groups
    if not core.is_global_admin(adapter, uid):
        return False
    spaces.settings_state().pop(("max", str(uid)), None)
    if text.startswith("/"):
        result = spaces.view()
    elif kind == "search":
        result = contacts.listing(uid, text.strip()[:100])
    else:
        try:
            result = groups.start(uid, None, spaces.normalize_field("name", text))
        except ValueError:
            result = prompt(adapter, uid, kind)
    await adapter.send_menu(uid, *result)
    return True


def resolve(adapter, uid, payload, parts):
    if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
        return None
    if parts[1] == "directory":
        saved = spaces.settings_state().get(("max", str(uid)), {})
        return saved.get("directory", {}).get(payload)
    if parts == ["m", "contacts"]:
        return ["contacts"]
    if parts == ["m", "groups"]:
        return ["groups"]
    if parts == ["m", "groups", "discovery"]:
        return ["groups", "discovery"]
    if parts == ["m", "groups", "new"] and spaces.only_global_admins():
        return ["groups", "new"]
    if len(parts) == 3 and parts[1] == "groups" and unassigned._number(parts[2]):
        return ["groups", "start", int(parts[2])]
    return None


async def menu(adapter, uid, action):
    from services import contacts, groups
    if action[0] == "contacts":
        return contacts.menu(adapter, uid, *action[1:])
    return await groups.menu(adapter, uid, *action[1:])
