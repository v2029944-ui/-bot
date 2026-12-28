"""Меню, правила и текстовые диалоги."""

import json
import sqlite3
from datetime import datetime
from heapq import merge
from itertools import islice
from secrets import token_urlsafe

import command_context
import comparison
import core
import dialog_state
import editor_rules
import ops
import post_footer
import spaces
from services import monitoring, review, review_media, unassigned, video_analysis

SERVICE_ACTIONS = {"service", "video_model", "video_model_set", *video_analysis.MODE_ACTIONS}
MANAGEMENT_ACTIONS = {
    "admin", "menu", "status", "check_llm", "inbox", "inretry", "upd", "updgo", "channels",
    "spaces", "space_add", "space", "space_fields", "space_edit", "space_save", "space_check", "directory", "contacts", "groups",
    "spaces_archive", "space_delete", "space_delete_archived", "space_restore", "space_apply", "unassigned", *SERVICE_ACTIONS,
}
COMMON_RULE_ACTIONS = {"common_rules", "common_rules_set", "common_rule_set", "common_rule_info", "common_add", "common_del",
                       "common_prompt", "common_prompt_edit", "common_prompt_set"}
_PEOPLE_CONFIRM_ACTIONS = {"proleok", "pdelok"}
PENDING_PAGE_SIZE = 8


def input_snapshot(adapter, uid):
    key = (adapter.name, str(uid))
    state = {}
    for name in ("WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA"):
        value = getattr(core, name).get(key)
        if value is not None:
            state[name] = value
    if key in core.WAITING_RULE:
        state["rule"] = core.WAITING_RULE.get(key)
    if key in post_footer.WAITING:
        state["footer"] = post_footer.WAITING[key]
    if (spaces.active_id(), str(uid)) in spaces.WAITING_MEMBER:
        state["member"] = True
    if spaces.INSTALLED and not spaces.active_id():
        if str(uid) in spaces.WAITING_CREATE:
            state["create"] = True
        settings = spaces.settings_state().get(key)
        if settings and settings.get("waiting"):
            state["settings"] = settings
    return state


def input_rows(adapter, uid, renew=True):
    if not core.is_admin(adapter, uid):
        return None
    snapshot = input_snapshot(adapter, uid)
    if not snapshot:
        return None
    pending = dialog_state.PendingMap(core.db, "input_cancel")
    key = (adapter.name, str(uid))
    serialized = json.dumps(snapshot, sort_keys=True)
    saved = pending.get(key)
    if not renew and saved and saved["snapshot"] == serialized:
        nonce = saved["nonce"]
    else:
        nonce = token_urlsafe(12)
        pending[key] = {"nonce": nonce, "snapshot": serialized}
    return [[("↩️ Отмена", f"m:cancel:{nonce}")]]


def clear_input(adapter, uid, *, include_root=False):
    key = (adapter.name, str(uid))
    dialog_state.PendingMap(core.db, "input_cancel").pop(key, None)
    for name in ("WAITING", "WAITING_EDIT", "WAITING_REJECT", "WAITING_MEDIA"):
        getattr(core, name).pop(key, None)
    core.WAITING_RULE.discard(key)
    post_footer.WAITING.pop(key, None)
    spaces.WAITING_MEMBER.discard((spaces.active_id(), str(uid)))
    if include_root or (spaces.INSTALLED and not spaces.active_id()):
        spaces.WAITING_CREATE.discard(str(uid))
        if spaces.INSTALLED:
            spaces.settings_state().pop(key, None)


def cancel_input(adapter, uid, payload):
    if not core.is_admin(adapter, uid):
        clear_input(adapter, uid)
        return core.SUBMISSION_HELP, None
    key = (adapter.name, str(uid))
    saved = dialog_state.PendingMap(core.db, "input_cancel").get(key)
    state = input_snapshot(adapter, uid)
    if (not saved or payload != "m:cancel:" + saved["nonce"] or not state
            or saved["snapshot"] != json.dumps(state, sort_keys=True)):
        return "Эта кнопка отмены устарела. Используйте кнопку под текущим запросом.", input_rows(adapter, uid, renew=False)
    clear_input(adapter, uid)
    if "WAITING_MEDIA" in state:
        media = state["WAITING_MEDIA"]
        return "Правка вложений отменена.", [[("📨 Открыть пост", f"d:show:{media['did']}:{media['attempt']}")]]
    for name in ("WAITING_EDIT", "WAITING_REJECT", "WAITING"):
        pending = state.get(name)
        if pending is not None:
            did, attempt = pending if isinstance(pending, (tuple, list)) else (pending, 1)
            return "Ввод отменён. Пост остался на проверке.", [[("📨 Открыть пост", f"d:show:{did}:{attempt}")]]
    if "footer" in state:
        return post_footer.view()
    if "rule" in state:
        rule_scope = state["rule"]
        if rule_scope == "common" or isinstance(rule_scope, dict):
            if not core.is_global_admin(adapter, uid):
                return "⛔ Общими правилами управляет главный администратор.", None
            return common_prompt_view() if isinstance(rule_scope, dict) else rules_view(common=True)
        return core.rules_view()
    if "member" in state:
        return core.people_view(adapter)
    if "settings" in state:
        if "directory_input" in state["settings"]:
            return spaces.view()
        return spaces.settings_card(state["settings"]["sid"])
    if "create" in state:
        return spaces.view()
    return "Ввод отменён.", core.menu_for(adapter, uid)


def rules_command(adapter: core.Adapter, user_id, text: str) -> str | None:
    """/rules, /rule_add, /rule_del — только для администраторов. None = это не наша команда."""
    cmd, _, arg = text.strip().partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd not in ("/rules", "/rule_add", "/rule_del") or not core.is_admin(adapter, user_id):
        return None
    if cmd == "/rules":
        return core.rules_view()[0]
    if cmd == "/rule_add":
        if not arg:
            return "Нажмите «Добавить правило» и отправьте текст."
        return editor_rules.add(arg)
    if not arg.isdigit():
        return "Удалите правило кнопкой 🗑 с его номером в списке."
    if len(arg) > 9 or int(arg) < 1:
        return "Правила с таким номером нет."
    def remove():
        row = core.db.execute("SELECT id FROM rules ORDER BY id LIMIT 1 OFFSET ?", (int(arg) - 1,)).fetchone()
        if not row:
            return "Правила с таким номером нет."
        core.db.execute("DELETE FROM rules WHERE id=?", (row["id"],))
        return "🗑 Правило удалено."
    return command_context.mutate("rule_delete", remove)



def _rule_page(table, total, requested):
    """Одна и та же выборка для текста и кнопок. Резерв под ⏸ сохраняет границы при переключении."""
    page, size = 0, 0
    items: list[tuple[int, sqlite3.Row]] = []
    cursor = core.db.execute(f"SELECT id,text,enabled,revision FROM {table} ORDER BY id DESC")
    for index, row in enumerate(cursor):
        number = total - index
        cost = len(f"{number}. ⏸ {row['text']}\n".encode("utf-16-le")) // 2
        if items and (len(items) >= 10 or size + cost > 3400):
            if page >= requested:
                return page, items[::-1], True
            page += 1
            items, size = [], 0
        items.append((number, row))
        size += cost
    return page, items[::-1], False


def rules_view(page=0, *, common=False) -> tuple[str, list]:
    enabled, revision = editor_rules.mode(common)
    table = editor_rules.table(common)
    prefix = "m:common_" if common else "m:"
    total = core.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    page, numbered, older = _rule_page(table, total, page)
    body = ("\n".join(f"{n}. {'' if r['enabled'] else '⏸ '}{r['text']}" for n, r in numbered)
            or ("Дополнительных правил пока нет." if common else "Пока пусто."))
    status = "применяются" if enabled else "отключены"
    title = "Общие правила для всех пространств" if common else "Правила стиля пространства"
    text = f"📝 {title} · {status}\n\n{body}"
    if enabled and numbered:
        text += "\n\nБот учитывает до 30 последних включённых правил, всего до 12 000 знаков."
    if total > len(numbered):
        text += f"\n\nСтраница {page + 1}. Показаны {len(numbered)} из {total}."
    if numbered:
        text += "\n\nНажмите номер, чтобы включить, отключить или удалить правило. ⏸ означает, что правило отключено."
    choices = [(f"№ {n}", f"{prefix}rule_info:{row['id']}:{row['revision']}:{page}") for n, row in numbered]
    buttons = [choices[i:i + 5] for i in range(0, len(choices), 5)]
    nav = []
    if page:
        nav.append(("← Более новые", f"{prefix}rules:{page - 1}"))
    if older:
        nav.append(("Более ранние →", f"{prefix}rules:{page + 1}"))
    if nav:
        buttons.append(nav)
    scope = "общие правила" if common else "правила пространства"
    label = f"⏸ Отключить {scope}" if enabled else f"▶️ Включить {scope}"
    buttons.append([(label, f"{prefix}rules_set:{int(not enabled)}:{revision}:{page}")])
    buttons.append([("➕ Добавить правило", f"{prefix}add")])
    if common:
        buttons.insert(0, [("📝 Промпт ЮМА", "m:common_prompt")])
    return text, buttons


def _rule_info(args, common):
    if not _valid_numbers(args, 3):
        return "Правило не найдено.", None
    rule_id, revision, page = map(int, args)
    prefix = "m:common_" if common else "m:"
    row = core.db.execute(f"SELECT text,enabled FROM {editor_rules.table(common)} WHERE id=? AND revision=?",
                          (rule_id, revision)).fetchone()
    if not row:
        text, rows = rules_view(page, common=common)
        return "Список изменился. Выберите правило заново.\n\n" + text, rows
    title = "Общее правило" if common else "Правило пространства"
    label = "⏸ Отключить" if row["enabled"] else "▶️ Включить"
    toggle = f"{prefix}rule_set:{rule_id}:{int(not row['enabled'])}:{revision}:{page}"
    return (f"{title} · {'включено' if row['enabled'] else 'отключено'}\n\n{row['text']}",
            [[(label, toggle), ("🗑 Удалить", f"{prefix}del:{rule_id}:{page}:{revision}")],
             [("← К правилам", f"{prefix}rules:{page}")]])


def common_prompt_view():
    prompt, enabled, revision = editor_rules.common_prompt()
    if enabled:
        status = "применяется" if editor_rules.mode(common=True)[0] else "на паузе вместе с общими правилами"
    else:
        status = "отключён"
    toggle = "⏸ Отключить промпт" if enabled else "▶️ Включить промпт"
    rows = [[("✏️ Изменить промпт", f"m:common_prompt_edit:{revision}")],
            [(toggle, f"m:common_prompt_set:{int(not enabled)}:{revision}")],
            [("← Общие правила", "m:common_rules")]]
    return f"Промпт ЮМА · {status}\n\n{prompt}", rows


async def on_menu(adapter: core.Adapter, user_id, payload: str) -> tuple[str, list | None]:
    """Нажатие кнопки меню (payload вида m:rules / m:add / m:del:5). Возвращает (текст, кнопки)."""
    uid = str(user_id)
    if not core.is_member(adapter, uid):
        return "⛔ У вас нет прав.", None
    if not spaces.is_review_inbox(payload):
        spaces.clear_review_confirmation(uid)
    if payload == "m:admin" and not core.is_admin(adapter, uid):
        return "⛔ Меню доступно только администратору.", None
    if payload == "m:cancel" or payload.startswith("m:cancel:"):
        return cancel_input(adapter, uid, payload)
    parts = payload.split(":")
    act = parts[1] if len(parts) > 1 else "menu"
    if act != "unassigned" and spaces.INSTALLED and core.is_global_admin(adapter, uid):
        unassigned.cancel(uid)
    if act not in video_analysis.MODE_ACTIONS and core.is_global_admin(adapter, uid):
        dialog_state.PendingMap(core.db, "video_auto_confirm").pop((adapter.name, uid), None)

    shortcut = _menu_shortcut(adapter, uid, act, parts)
    if shortcut is not None:
        return shortcut
    common = act in COMMON_RULE_ACTIONS
    models = comparison.is_menu_action(act)
    denied = _menu_restriction(adapter, uid, act, payload, common=common, models=models)
    if denied is not None:
        return denied
    if payload == "m:check_llm":
        if not core.can_status(adapter, uid):
            return "⛔ Проверка нейросети доступна администратору.", None
        return await monitoring.check_llm(), None

    # Подтверждения должны прочитать сохранённую форму до очистки ввода.
    if act == "space_save":
        return await spaces.settings_menu(adapter, uid, payload, parts)
    if act == "space_apply":
        return await spaces.lifecycle_menu(adapter, uid, payload, parts)
    if act in ("directory", "contacts", "groups"):
        from services import directory
        if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
            return "⛔ Справочники доступны только главному администратору.", None
        action = directory.resolve(adapter, uid, payload, parts)
        if not action:
            return directory.STALE
        clear_input(adapter, uid, include_root=True)
        comparison.picker_state().pop((adapter.name, uid), None)
        dialog_state.PendingMap(core.db, "people_confirmation").pop((adapter.name, uid), None)
        return await directory.menu(adapter, uid, action)
    if not models:
        comparison.picker_state().pop((adapter.name, uid), None)
    clear_input(adapter, uid, include_root=True)
    if act not in _PEOPLE_CONFIRM_ACTIONS:
        dialog_state.PendingMap(core.db, "people_confirmation").pop((adapter.name, uid), None)

    if act in core.PEOPLE_ACTS:
        return await _people_action(adapter, uid, act, parts, payload)
    if common or act in ("post_settings", "rules", "rules_set", "rule_set", "rule_info", "del", "add"):
        return _rules_menu(adapter, uid, act.removeprefix("common_"), parts, common)
    if models:
        return await _model_menu(adapter, uid, parts, payload)
    if act.startswith("footer"):
        return _footer_menu(adapter, uid, parts)
    return await _navigation_menu(adapter, uid, act, parts, payload)


def _menu_shortcut(adapter, uid, act, parts):
    """Переходы, сохраняющие незавершённый ввод, включая старые кнопки."""
    if act in ("root_mode", "root_workspace"):
        if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
            return core.SUBMISSION_HELP, None
        if act == "root_workspace" and not spaces.management_only():
            return spaces.settings_card(0)
        return "Управление ботом", core.menu_for(adapter, uid)
    if parts[:3] == ["m", "pending", "all"]:
        if not spaces.INSTALLED or not core.is_global_admin(adapter, uid):
            return "⛔ Общий список доступен только главному администратору.", None
        return _global_review_menu(uid, parts)
    if act == "space_check":
        rows = [[("Проверить все каналы", "w:0:m:channels")]] if spaces.global_admin(uid) else None
        return "Проверка каналов теперь доступна главному администратору в разделе «Обслуживание».", rows
    if act in ("notif", "nset"):
        if not core.is_admin(adapter, uid):
            return core.SUBMISSION_HELP, None
        return "Уведомления приходят сразу со звуком.", core.menu_for(adapter, uid)
    return None


def _menu_restriction(adapter, uid, act, payload, *, common, models):
    if common and (not spaces.INSTALLED or not core.is_global_admin(adapter, uid)):
        return "⛔ Общие правила меняет только главный администратор из панели управления.", None
    if models:
        if spaces.INSTALLED and not core.is_global_admin(adapter, uid):
            rows = [[("🤖 Модели генерации", "w:0:m:compare")]] if spaces.global_admin(uid) else None
            return "Общие модели генерации настраивает главный администратор в разделе «Обслуживание».", rows
        if not core.is_admin(adapter, uid):
            return "⛔ Настройка доступна только администратору.", None
    if spaces.in_management_only():
        if not core.is_global_admin(adapter, uid):
            return "Откройте рабочее пространство или попросите администратора добавить вас в команду.", None
        if (act not in MANAGEMENT_ACTIONS and not common and not models) or payload == "m:status:workspace":
            return "Выберите команду в «Команды и люди».", core.menu_for(adapter, uid)
    return None


async def _people_action(adapter, uid, act, parts, payload):
    if act in ("upd", "updgo"):
        if spaces.active_id():
            return "Эта операция доступна главному администратору в основном пространстве.", None
        if not core.is_global_admin(adapter, uid):
            return "⛔ Обновление запускает только администратор из MAX_ADMINS (главный).", None
    if not core.is_admin(adapter, uid):
        return "⛔ Людей добавляет только администратор.", None
    if act in _PEOPLE_CONFIRM_ACTIONS:
        saved = dialog_state.PendingMap(core.db, "people_confirmation").pop((adapter.name, uid), None)
        if act == "proleok" and len(parts) == 5:
            target = parts[3]
        elif act == "pdelok" and len(parts) == 4:
            target = parts[2]
        else:
            target = ""
        expected = saved.get("payload") if isinstance(saved, dict) else None
        person = core._person(adapter, target)
        revision = [person["role"], person["created"]] if person else None
        if payload != expected or revision != (saved or {}).get("revision"):
            return "Это подтверждение больше не действует. Откройте человека и подтвердите действие заново.", None
        parts = parts[:-1]
    return await core.people_menu(adapter, act, parts, uid)


def _rules_menu(adapter, uid, act, parts, common):
    if common and act in ("prompt", "prompt_edit", "prompt_set"):
        return _prompt_menu(adapter, uid, act, parts[2:])
    if not core.is_admin(adapter, uid):
        return "⛔ Настройки меняет только администратор.", None
    if act == "post_settings":
        return "Настройки постов\nЗдесь меняются стиль текста и ссылка для этого пространства.", [[("📝 Правила стиля", "m:rules")],
                                    [("🔗 Ссылка в постах", "m:footer")]]
    if act == "rules":
        return rules_view(_menu_page(parts[2:]), common=common)
    if act == "rule_info":
        return _rule_info(parts[2:], common)
    if act in ("rules_set", "rule_set"):
        return _set_rule(act, parts, common)
    if act == "del" and 3 <= len(parts) <= 5 and _valid_numbers(parts[2:], len(parts) - 2):
        table = editor_rules.table(common)

        def remove():
            clause, args = (" AND revision=?", (int(parts[4]),)) if len(parts) == 5 else ("", ())
            count = core.db.execute(f"DELETE FROM {table} WHERE id=?{clause}", (int(parts[2]), *args)).rowcount
            return "removed" if count else "stale"

        result = command_context.mutate("rule_delete_button", remove)
        text, rows = rules_view(_menu_page(parts[3:4]), common=common)
        notice = "Правило удалено." if result == "removed" else "Список изменился. Выберите правило заново."
        return notice + "\n\n" + text, rows
    if act == "add":
        core.WAITING_RULE.add((adapter.name, uid), "common" if common else True)
        prompt = "Напишите общее правило для всех пространств." if common else "Напишите текст нового правила одним сообщением."
        return "✏️ " + prompt, input_rows(adapter, uid)
    return "Выберите действие:", core.menu_for(adapter, uid)


def _menu_page(args):
    return int(args[0]) if len(args) == 1 and args[0].isdecimal() and len(args[0]) < 8 else 0


async def _navigation_menu(adapter, uid, act, parts, payload):
    if act == "unassigned":
        return await unassigned.menu(adapter, uid, parts[2:])
    if act in SERVICE_ACTIONS:
        return _service_menu(adapter, uid, parts)
    if act == "channels":
        from services import channels
        return await channels.report(adapter, uid, parts)
    if act in ("member", "space_member", "inv", "invn"):  # старые кнопки ведут в действующее добавление
        if not core.is_admin(adapter, uid):
            return "⛔ Людей добавляет только администратор пространства.", None
        spaces.WAITING_MEMBER.add((spaces.active_id(), uid))
        return "Отправьте ID человека в MAX. Он будет добавлен как участник.", input_rows(adapter, uid)
    if act in ("space", "space_fields", "space_edit"):
        return await spaces.settings_menu(adapter, uid, payload, parts)
    if act in ("spaces_archive", "space_delete", "space_delete_archived", "space_restore", "space_archive"):
        return await spaces.lifecycle_menu(adapter, uid, payload, parts)
    if act in ("spaces", "space_add"):
        if spaces.active_id() != 0 or not spaces.global_admin(uid):
            return "⛔ Пространства создаёт главный администратор.", None
        if act == "space_add":
            spaces.select_for_user(uid, 0)
            spaces.WAITING_CREATE.add(uid)
            rows = input_rows(adapter, uid)
            from services import groups
            if spaces.only_global_admins() and any(key[0] == "max" for key in groups.catalog()[2]):
                rows.append([("📢 Выбрать группы из списка", "m:groups:new")])
            return spaces.input_help(), rows
        return spaces.view(_menu_page(parts[2:]))
    if act in ("admin", "menu"):
        if spaces.INSTALLED and core.is_global_admin(adapter, uid):
            return "Управление ботом", core.menu_for(adapter, uid)
        if not core.is_admin(adapter, uid):
            return core.SUBMISSION_HELP, None
        return "Меню администратора:", core.menu_for(adapter, uid)
    if act == "pending":
        if not core.is_admin(adapter, uid):
            return "⛔ Посты проверяет и публикует администратор. Присылайте фото или видео с подписью.", None
        return core.pending_view(adapter, _menu_page(parts[2:3]), uid)
    if act in ("inbox", "inretry"):
        return _inbox_menu(adapter, uid, parts)
    if act == "status":
        return await status_view(adapter, uid, workspace=payload == "m:status:workspace")
    return "Выберите действие:", core.menu_for(adapter, uid)


def _service_menu(adapter, uid, parts):
    act = parts[1]
    if act == "service":
        if not core.is_admin(adapter, uid):
            return core.SUBMISSION_HELP, None
        rows = [[("📊 Статус", "m:status"), ("📥 Очередь материалов", "m:inbox")]]
        if core.is_global_admin(adapter, uid):
            from services import telegram_discovery
            models = [("🤖 Модели генерации", "m:compare")]
            if video_analysis.configured():
                models.append(("🎬 Разбор видео", "m:video_mode"))
            channels = [("Проверить каналы", "m:channels")]
            if telegram_discovery.bot_id():
                channels.append(("Поиск групп Telegram", "m:groups:discovery"))
            rows += [models, channels, [("🔄 Обновить", "m:upd")]]
            return "Обслуживание\n\n" + video_analysis.status(), rows
        return "Обслуживание", rows
    if adapter.name != "max" or not core.is_global_admin(adapter, uid):
        return "⛔ Настройки разбора видео меняет главный администратор.", None
    if act in video_analysis.MODE_ACTIONS:
        return video_analysis.mode_menu(parts, uid)
    return video_analysis.model_menu(parts)


async def _model_menu(adapter, uid, parts, payload):
    act = parts[1]
    if act == "compare_refresh":
        return await comparison.menu(refresh=True, adapter=adapter, uid=uid)
    if act == "compare_toggle" or (act == "compare_set" and spaces.INSTALLED):
        text, rows = await comparison.menu(adapter=adapter, uid=uid)
        return "Эта кнопка устарела. Используйте новую кнопку ниже.\n\n" + text, rows
    if act == "compare_set":
        if len(parts) != 3 or parts[2] not in ("0", "1"):
            return "Неизвестное состояние сравнения.", None
        return await comparison.menu(enabled=parts[2] == "1", adapter=adapter, uid=uid)
    return await comparison.menu(adapter=adapter, uid=uid, action=payload)


def _footer_menu(adapter, uid, parts):
    act = parts[1]
    if not core.is_admin(adapter, uid):
        return "⛔ Настройка доступна только администратору.", None
    field = act.removeprefix("footer_")
    if act == "footer_toggle":
        text, rows = post_footer.view()
        return "Эта кнопка устарела. Используйте новую кнопку ниже.\n\n" + text, rows
    if act == "footer_set":
        if len(parts) != 3 or parts[2] not in ("0", "1"):
            return "Неизвестное состояние ссылки.", None
        c = post_footer.config()
        enabled = parts[2] == "1"
        if enabled and not (c["max"] or c["tg"]):
            return "Сначала задайте хотя бы один адрес.", post_footer.view()[1]
        c["enabled"] = enabled
        post_footer.save(c)
    elif field in ("text", "max", "tg", "marker"):
        post_footer.WAITING[(adapter.name, uid)] = field
        if field == "marker":
            return "Пришлите маркер без пробелов (до 32 знаков), например {bot}.", input_rows(adapter, uid)
        return ("Пришлите текст ссылки (до 80 знаков). " if field == "text" else
                "Пришлите HTTPS-адрес бота или «-», чтобы убрать ссылку для этого канала."), input_rows(adapter, uid)
    return post_footer.view()


def _inbox_menu(adapter, uid, parts):
    if not core.is_admin(adapter, uid):
        return "⛔ Очередь доступна только администратору.", None
    import max_queue
    all_spaces = core.is_global_admin(adapter, uid)
    page = 0
    notice = ""
    if parts[1] == "inbox" and _valid_numbers(parts[2:], 1):
        page = int(parts[2])
    elif parts[1] == "inretry":
        # Кнопки первой попытки без суффикса совместимы с версией 0.
        if len(parts) == 3 or (len(parts) == 5 and _valid_numbers(parts[3:], 2)):
            version, page = (0, 0) if len(parts) == 3 else (int(parts[3]), int(parts[4]))
            if not max_queue.retry(parts[2], version, all_spaces=all_spaces):
                notice = "Эта кнопка устарела. Проверьте актуальную очередь.\n\n"
    text, rows = max_queue.view(all_spaces=all_spaces, page=page)
    return notice + text, rows


def _valid_numbers(parts, count):
    return len(parts) == count and all(p.isascii() and p.isdecimal() and len(p) <= 18 for p in parts)


def _prompt_menu(adapter, uid, act, number_parts):
    if act == "prompt":
        return common_prompt_view()
    if not _valid_numbers(number_parts, 1 if act == "prompt_edit" else 2):
        return common_prompt_view()
    prompt_revision = int(number_parts[-1])
    if act == "prompt_set" and number_parts[0] in ("0", "1"):
        result = editor_rules.save_common_prompt(prompt_revision, enabled=number_parts[0] == "1")
        message, rows = common_prompt_view()
        return f"{result}\n\n{message}", rows
    if act == "prompt_edit" and prompt_revision == editor_rules.common_prompt()[2]:
        spaces.select_for_user(uid, 0)
        core.WAITING_RULE.add((adapter.name, uid), {"prompt_revision": prompt_revision})
        return f"Пришлите новый промпт одним сообщением, до {editor_rules.PROMPT_CHARS} знаков.", input_rows(adapter, uid)
    message, rows = common_prompt_view()
    return "Промпт уже изменился. Используйте актуальные кнопки.\n\n" + message, rows


def _set_rule(act, parts, common):
    if not _valid_numbers(parts[2:], 4 if act == "rule_set" else 3):
        return "Настройка правила не найдена.", None
    state, rule_revision, page = map(int, parts[-3:])
    if state not in (0, 1):
        return "Настройка правила не найдена.", None
    result = (editor_rules.set_rule(int(parts[2]), bool(state), rule_revision, common) if act == "rule_set"
              else editor_rules.set_mode(bool(state), rule_revision, common))
    text, rows = rules_view(page, common=common)
    return f"{result}\n\n{text}", rows


async def status_view(adapter, uid, *, workspace=False):
    if not core.can_status(adapter, uid):
        return "⛔ Статус показывается администратору.", None
    whole_bot = not workspace and core.is_global_admin(adapter, uid)
    text = await core.status_text(adapter, include_global=whole_bot)
    if spaces.INSTALLED:
        heading = "Общий статус бота" if whole_bot else "Статус команды"
        text = f"{heading}\n\n{text}"
    return text, [[("🧪 Проверить нейросеть (платно)", "m:check_llm")]]


def _pending_filter(adapter, uid):
    clauses = ["status='pending'"]
    args: list[str | None] = []
    if uid is None or not core.can_manage_draft(adapter, uid, {"platform": adapter.name, "author_id": str(uid)}):
        clauses.append("0")
    elif not core.is_admin(adapter, uid):
        if core._approval_adapter({"platform": adapter.name}, adapter) is not adapter:
            clauses.append("0")
        clauses.extend(("platform=?", "author_id=?"))
        args.extend((adapter.name, str(uid)))
    else:
        platforms = [r[0] for r in core.db.execute("SELECT DISTINCT platform FROM drafts WHERE status='pending'")
                     if core._approval_adapter({"platform": r[0]}, adapter) is adapter]
        clauses.append("(" + " OR ".join("platform IS ?" for _ in platforms) + ")" if platforms else "0")
        args.extend(platforms)
    return " AND ".join(clauses), args


def _pending_page(page, total):
    return min(max(0, page), max(0, (total - 1) // PENDING_PAGE_SIZE))


def pending_view(adapter, page=0, uid=None):
    where, args = _pending_filter(adapter, uid)
    total = core.db.execute("SELECT COUNT(*) FROM drafts WHERE " + where, args).fetchone()[0]
    page = _pending_page(page, total)
    drafts = core.db.execute("SELECT * FROM drafts WHERE " + where + " ORDER BY created,id LIMIT ? OFFSET ?",
                            (*args, PENDING_PAGE_SIZE, page * PENDING_PAGE_SIZE)).fetchall()
    return _render_pending(((None, "", row) for row in drafts), total, page, "m:pending", "На проверке")


def _workspace_pending_entries(db, sid, name, where, args):
    for row in db.execute("SELECT id,author_name,source_text,post,created,attempts,published_to,publish_errors "
                          "FROM drafts WHERE " + where + " ORDER BY created,id", args):
        yield sid, name, row


def _review_workspaces():
    root = spaces.root()
    ready = root.db.execute("SELECT id,name FROM workspaces WHERE state='ready' ORDER BY id").fetchall()
    workspaces = [(row["id"], row["name"], spaces.OPEN[row["id"]]) for row in ready if row["id"] in spaces.OPEN]
    if not spaces.management_only():
        workspaces.append((0, root.name, None))
    return workspaces


_DISCARDABLE = "COALESCE(published_to,'')='' AND COALESCE(NULLIF(publish_progress,''),'{}')='{}'"


def _global_review_menu(uid, parts):
    pending = dialog_state.PendingMap(spaces.root().db, "review_clear")
    key = ("max", uid)
    action = parts[3] if len(parts) > 3 else ""
    if action == "clear" and len(parts) == 4:
        pending.pop(key, None)
        snapshot = {}
        for sid, _, space in _review_workspaces():
            with spaces.enter(space):
                where, args = _pending_filter(core.ADAPTERS["max"], uid)
                drafts = core.db.execute(
                    "SELECT id,attempts FROM drafts WHERE " + where + " AND " + _DISCARDABLE, args).fetchall()
                if drafts:
                    snapshot[str(sid)] = [(draft["id"], draft["attempts"]) for draft in drafts]
        count = sum(map(len, snapshot.values()))
        if not count:
            text, rows = _global_pending_view(uid, 0)
            return "В очереди нет черновиков, которые можно удалить.\n\n" + text, rows
        token = token_urlsafe(12)
        pending[key] = {"token": token, "drafts": snapshot}
        return (f"Удалить черновики на всех страницах очереди? Всего к удалению: {count}.\n"
                "Удаление необратимо. Новые черновики и посты с начатой публикацией сохранятся. "
                "Авторам уведомления не отправляются.",
                [[("Да, удалить все", f"m:pending:all:clearyes:{token}")],
                 [("Отмена", "m:pending:all:0")]])
    if action == "clearyes":
        saved = pending.get(key)
        if len(parts) != 5 or not saved or saved["token"] != parts[4]:
            text, rows = _global_pending_view(uid, 0)
            return "Подтверждение устарело. Откройте актуальный список и повторите действие.\n\n" + text, rows
        pending.pop(key, None)
        snapshot = saved["drafts"]
        count = sum(map(len, snapshot.values()))
        removed = 0
        for sid, _, space in _review_workspaces():
            with spaces.enter(space):
                adapter = core.ADAPTERS["max"]
                for did, attempt in snapshot.get(str(sid), ()):
                    draft, _ = review.discard_draft(adapter, uid, did, attempt)
                    removed += int(draft is not None)
        text, rows = _global_pending_view(uid, 0)
        result = f"Черновиков удалено: {removed}."
        if removed < count:
            result += f" Пропущено: {count - removed}."
        return result + "\n\n" + text, rows
    pending.pop(key, None)
    page = int(action) if len(parts) == 4 and action.isascii() and action.isdecimal() and len(action) < 8 else 0
    return _global_pending_view(uid, page)


def _global_pending_view(uid, page):
    workspaces = _review_workspaces()
    total = 0
    discardable = 0
    sources = []
    for sid, name, space in workspaces:
        with spaces.enter(space):
            db = space.db if space is not None else spaces.root().db
            adapter = core.ADAPTERS["max"]
            where, args = _pending_filter(adapter, uid)
            count, eligible = db.execute(
                f"SELECT COUNT(*), COALESCE(SUM({_DISCARDABLE}),0) FROM drafts WHERE " + where, args).fetchone()
            if count:
                total += count
                discardable += eligible
                sources.append(_workspace_pending_entries(db, sid, name, where, args))
    page = _pending_page(page, total)
    offset = page * PENDING_PAGE_SIZE
    drafts = merge(*sources, key=lambda entry: (entry[2]["created"], entry[0], entry[2]["id"]))
    text, rows = _render_pending(islice(drafts, offset, offset + PENDING_PAGE_SIZE), total, page,
                                 "m:pending:all", "На проверке во всех пространствах")
    if discardable:
        rows.append([("🗑 Удалить все", "m:pending:all:clear")])
    return text, rows


def _render_pending(entries, total, page, action, title):
    heading = f"📋 {title}: {total}."
    if total > PENDING_PAGE_SIZE:
        heading += f" Страница {page + 1}."
    elif not total:
        heading += "\nНовых постов для проверки пока нет."
    lines = [heading]
    rows = []
    for sid, workspace_name, row in entries:
        d = dict(row)
        scope = f"{' '.join(workspace_name.split())[:80]} (№{sid}) · " if sid is not None else ""
        prefix = f"w:{sid}:" if sid is not None else ""
        label = f"№{d['id']} · {' '.join(workspace_name.split())[:36]}" if sid is not None else f"№{d['id']}"
        date = datetime.fromtimestamp(d["created"], ops._tz()).strftime("%d.%m %H:%M")
        name = (d["author_name"] or "Сотрудник")[:40]
        snippet = " ".join((d["post"] or d["source_text"] or "").split())[:120]
        if sid is not None:
            snippet = snippet.encode("utf-16-le")[:200].decode("utf-16-le", errors="ignore")
        partial = " · публикация не завершена" if d["published_to"] else ""
        lines.append(f"\n№{d['id']} · {scope}{name} · {date}{partial}\n{snippet}")
        rows.append([(f"📨 Открыть {label}", f"{prefix}d:show:{d['id']}:{d['attempts']}")])
        if d["published_to"] or d.get("publish_errors") not in (None, "", "{}"):
            rows.append([(f"📊 Публикация {label}", f"{prefix}d:pubstatus:{d['id']}:{d['attempts']}")])
    nav = []
    if page:
        nav.append(("← Назад", f"{action}:{page - 1}"))
    if (page + 1) * PENDING_PAGE_SIZE < total:
        nav.append(("Далее →", f"{action}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("🔄 Обновить список", f"{action}:{page}")])
    return "\n".join(lines), rows


async def save_rule_input(adapter, uid, text, common=False):
    key = (adapter.name, uid)
    core.WAITING_RULE.discard(key)
    if text.lower().startswith("/cancel"):
        await adapter.notify(uid, "Отменено.")
        return True
    result = editor_rules.add(text, common=common)
    if result.startswith("Пришлите"):
        core.WAITING_RULE.add(key, "common" if common else True)
    message, rows = rules_view(common=common)
    await adapter.send_menu(uid, result + "\n\n" + message, rows)
    return True


async def save_prompt_input(adapter, uid, key, text, revision):
    if text == "/cancel":
        core.WAITING_RULE.discard(key)
        await adapter.send_menu(uid, *common_prompt_view())
        return True
    result = editor_rules.save_common_prompt(revision, text=text)
    if result.startswith("Пришлите"):
        await adapter.send_menu(uid, result, input_rows(adapter, uid))
    else:
        core.WAITING_RULE.discard(key)
        message, rows = common_prompt_view()
        await adapter.send_menu(uid, f"{result}\n\n{message}", rows)
    return True


async def on_text(adapter: core.Adapter, user_id, text: str) -> bool:
    """Текст от участника или администратора: кнопки нижнего меню, текст нового правила, комментарий к посту, старые команды.
    True = сообщение обработано."""
    uid, t = str(user_id), text.strip()
    cmd = t.split(maxsplit=1)[0].split("@")[0].lower() if t.startswith("/") else ""
    if cmd in ("/cancel", "/status"):
        spaces.clear_review_confirmation(uid)
        comparison.picker_state().pop((adapter.name, uid), None)
    if cmd == "/status":
        return await _status_input(adapter, uid)
    if (spaces.only_global_admins() and adapter.name == "max" and
            (cmd == "/team" or (cmd in ("/menu", "/myspace") and not core.is_admin(adapter, uid)
                                and len(spaces.submission_teams(uid)) > 1))):
        await adapter.send_menu(uid, *spaces.submission_menu(uid))
        return True
    if spaces.INSTALLED and await spaces.settings_input(adapter, uid, t):
        return True
    if spaces.INSTALLED and await spaces.create_input(adapter, uid, t):
        return True
    if not spaces.in_management_only() and await spaces.member_input(adapter, uid, t):
        return True
    if not core.is_member(adapter, uid):
        return False
    if t in ("/menu", "/admin", "/myspace"):
        action = "m:admin" if core.is_admin(adapter, uid) else "m:menu"
        message, rows = await core.on_menu(adapter, uid, action)
        await adapter.send_menu(uid, message, rows)
        return True
    if not core.is_admin(adapter, uid):
        if input_snapshot(adapter, uid) or t in core.LABELS:
            clear_input(adapter, uid)
            await adapter.send_menu(uid, core.SUBMISSION_HELP, None)
            return True
        return False
    key = (adapter.name, uid)
    rule_scope = core.WAITING_RULE.get(key)
    if rule_scope == "common" or isinstance(rule_scope, dict):
        return await _common_rule_input(adapter, uid, key, t, rule_scope)
    if spaces.in_management_only():
        await adapter.send_menu(uid, "Управление ботом", core.menu_for(adapter, uid))
        return True
    return await _workspace_input(adapter, uid, key, t, cmd)


async def _status_input(adapter, uid):
    if not core.is_member(adapter, uid):
        return False
    message, rows = await status_view(adapter, uid)
    if rows:
        await adapter.send_menu(uid, message, rows)
    else:
        await adapter.notify(uid, message)
    return True


async def _common_rule_input(adapter, uid, key, text, rule_scope):
    if not core.is_global_admin(adapter, uid):
        core.WAITING_RULE.discard(key)
        await adapter.notify(uid, "⛔ Общие правила меняет только главный администратор.")
        return True
    if text.startswith("/") and text != "/cancel":
        await adapter.notify(uid, "Пришлите текст или нажмите «Отмена».")
        return True
    if isinstance(rule_scope, dict):
        return await save_prompt_input(adapter, uid, key, text, rule_scope["prompt_revision"])
    return await save_rule_input(adapter, uid, text, common=True)


async def _workspace_input(adapter, uid, key, text, cmd):
    if text == "/cancel":
        dialog_state.PendingMap(core.db, "people_confirmation").pop(key, None)
    if key in core.WAITING_MEDIA:
        if text == "/cancel":
            core.WAITING_MEDIA.pop(key, None)
            await adapter.notify(uid, "Правка вложений отменена.")
        else:
            await adapter.notify(uid, review_media.PROMPT)
        return True
    if key in post_footer.WAITING:
        return await _footer_input(adapter, uid, key, text)
    if text in core.LABELS:
        msg, rows = await core.on_menu(adapter, uid, core.LABELS[text])
        await adapter.send_menu(uid, msg, rows)
        return True

    # Команды правил не должны стать текстом поста, причиной отклонения или комментарием.
    rule_command = cmd in ("/rules", "/rule_add", "/rule_del")
    if key in core.WAITING_REJECT and not rule_command:
        return await _reject_input(adapter, uid, key, text, cmd)
    if cmd and cmd not in core.SAFE_CMDS and (key in core.WAITING_EDIT or key in core.WAITING_RULE or key in core.WAITING):
        await adapter.notify(uid, "Неизвестная команда. Пришлите текст или нажмите «Отмена».")
        return True
    if key in core.WAITING_EDIT and not rule_command:
        return await _edit_input(adapter, uid, key, text, cmd)
    if key in core.WAITING_RULE and not core.is_admin(adapter, uid):
        core.WAITING_RULE.discard(key)
        await adapter.notify(uid, "⛔ Настройки меняет только администратор.")
        return True
    if key in core.WAITING_RULE and not rule_command:
        return await save_rule_input(adapter, uid, text)
    if text.lower().startswith("/cancel") and await core.on_comment(adapter, uid, text):
        return True
    reply = core.rules_command(adapter, uid, text)  # команды важнее ожидания комментария: не улетают в LLM
    if reply:
        await adapter.send_menu(uid, reply, core.rules_view()[1])
        if key in core.WAITING:
            await adapter.notify(uid, "✏️ Жду комментарий к посту.")
        return True
    return await core.on_comment(adapter, uid, text)


async def _footer_input(adapter, uid, key, text):
    if not core.is_admin(adapter, uid):
        post_footer.WAITING.pop(key, None)
        await adapter.notify(uid, "⛔ Настройка доступна только администратору.")
        return True
    if text == "/cancel":
        post_footer.WAITING.pop(key, None)
        await adapter.send_menu(uid, *post_footer.view())
        return True
    field = post_footer.WAITING[key]
    try:
        value = post_footer.validate(field, text)
    except ValueError as e:
        await adapter.notify(uid, core.err(e))
        return True
    c = post_footer.config()
    c[field] = value
    post_footer.save(c)
    post_footer.WAITING.pop(key, None)
    await adapter.send_menu(uid, *post_footer.view())
    return True


async def _reject_input(adapter, uid, key, text, cmd):
    if cmd == "/cancel":
        core.WAITING_REJECT.pop(key, None)
        await adapter.notify(uid, "Отклонение отменено. Пост остался на проверке.")
        return True
    if cmd or not text or len(text.encode("utf-16-le")) // 2 > 1000:
        await adapter.notify(uid, "Пришлите причину текстом до 1000 знаков или нажмите «Отмена».")
        return True
    did, attempt = core.WAITING_REJECT.pop(key)
    _, message = await core.reject_post(adapter, uid, did, attempt, text)
    await adapter.notify(uid, message)
    return True


async def _edit_input(adapter, uid, key, text, cmd):
    did, attempt = core.WAITING_EDIT[key]
    if cmd == "/cancel":
        core.WAITING_EDIT.pop(key, None)
        await adapter.notify(uid, "Отменено. Кнопки под постом работают как раньше.")
        return True
    keep, msg = await core._apply_edit(adapter, uid, did, attempt, text)
    if not keep:
        core.WAITING_EDIT.pop(key, None)
    await adapter.notify(uid, msg)
    return True
