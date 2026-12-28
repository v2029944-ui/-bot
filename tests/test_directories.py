import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import ChatMemberAdministrator
from conftest import run
from test_managed_teams import add_member, add_team
from test_managed_teams import managed as managed
from test_workspace_deletion import confirm
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import core
import spaces
import tg
from services import channels, contacts
from services import telegram_discovery as discovery


def click(ad, payload, uid="1"):
    return run(core.on_menu(ad, uid, payload))


def find(screen, label):
    return next(payload for row in screen[1] for text, payload in row if label in text)


def follow(ad, screen, *labels, uid="1"):
    for label in labels:
        screen = click(ad, find(screen, label), uid)
    return screen


def contact(ad, uid=77):
    run(ad.on_message({"sender": {"user_id": uid, "first_name": "Ольга", "last_name": "Иванова", "username": "Olya"},
                       "recipient": {"chat_type": "dialog"}, "body": {"text": "частное сообщение"}}))


def test_real_callbacks_search_person_and_add_with_one_shot_confirmation(managed):
    ad, messages = managed
    a = add_team(ad, "Цех\n-101")
    contact(ad)
    run(ad.handle({"update_type": "bot_started", "user": {"user_id": 88, "name": "Борис"}}))
    run(ad.on_message({"sender": {"user_id": 99}, "recipient": {"chat_type": "chat"}, "body": {"text": "x"}}))
    contacts.remember({"user_id": 90, "is_bot": True})
    assert not set(contacts._known()).intersection({"99", "90"})
    assert "88" in contacts._known()
    assert "частное сообщение" not in str(contacts._known())

    def tap(payload):
        run(ad.handle({"update_type": "message_callback", "callback": {
            "user": {"user_id": 1}, "callback_id": "tap", "payload": "w:0:" + payload}}))
        return messages[-1][1:]

    screen = tap("m:spaces")
    for name in ("Все пользователи", "Поиск"):
        screen = tap(find(screen, name))
    run(ad.on_message({"sender": {"user_id": 1}, "body": {"text": "олЬгА"}}))
    screen = messages[-1][1:]
    assert "Борис" not in str(screen)
    screen = tap(find(screen, "Ольга Иванова"))
    assert "ID MAX 77" in screen[0] and "Последнее обращение" in screen[0] and "@Olya" in screen[0]
    screen = tap(find(screen, "Добавить"))
    assert "Цех" in screen[0] and "77" in screen[0]
    save = find(screen, "Подтвердить")
    assert "устарела" in click(ad, save, "2")[0]
    assert "Доступ изменён" in tap(save)[0]
    assert "устарела" in tap(save)[0]
    assert not core.is_member(ad, "77") and spaces.submission_teams("77") == {a.id: "Цех"}
    assert not core.db.execute("SELECT 1 FROM requests WHERE uid='77'").fetchone()
    assert "Ольга" in str(click(ad, "m:contacts"))


@pytest.mark.parametrize("mode", ["move", "rollback", "revoke", "remove"])
def test_transfer_only_selected_team_and_recheck_source(managed, mode):
    ad, _ = managed
    first, second, third = [add_team(ad, f"Цех {i}\n-{i}") for i in (11, 22, 33)]
    contact(ad)
    add_member(first, "77")
    add_member(second, "77")
    first.db.execute("INSERT INTO drafts(platform,author_id,status) VALUES('max','77','pending')")
    first.db.commit()
    core.db.execute("INSERT INTO prefs(platform,uid,key,value) VALUES('max','77','submission_team',?)", (str(first.id),))
    core.db.commit()
    card = follow(ad, click(ad, "m:contacts"), "Ольга")
    prompt = follow(ad, card, "Убрать" if mode == "remove" else "Перевести", "Цех 11")
    if mode != "remove":
        assert "Цех 33" in prompt[0]
    if mode == "rollback":
        third.db.execute("""CREATE TRIGGER deny BEFORE INSERT ON people BEGIN SELECT RAISE(ABORT,'failed'); END""")
        third.db.commit()
    if mode == "revoke":
        with spaces.enter(first):
            core._remove_person(core.ADAPTERS["max"], "77", "Автор")
    result = follow(ad, prompt, "Подтвердить")
    assert "77" in second.memory["ADAPTERS"]["max"].allowed
    assert first.db.execute("SELECT 1 FROM drafts WHERE author_id='77'").fetchone()
    assert not third.db.execute("SELECT 1 FROM drafts").fetchone()
    assert ("77" in third.memory["ADAPTERS"]["max"].allowed) == (mode == "move")
    assert bool(first.db.execute("SELECT 1 FROM people WHERE uid='77'").fetchone()) == (mode == "rollback")
    if mode == "move":
        assert spaces.submission_workspace("77") == third.id
    elif mode == "revoke":
        assert "устарела" in result[0]
    elif mode == "remove":
        assert spaces.submission_workspace("77") is None
    else:
        assert "Не удалось" in result[0]


def test_import_contacts_private_max_only_and_directory_authorization(runtime):
    ad, _ = runtime
    team = spaces.get(create(ad)["id"])
    team.db.execute("INSERT INTO drafts(platform,author_id,author_name) VALUES('max','77','Ирина'),('tg','88','Сергей')")
    team.db.commit()
    contacts.import_known()
    assert "Ирина" in str(click(ad, "m:contacts")) and "Сергей" not in str(click(ad, "m:contacts"))
    assert "max_contacts" not in {r[0] for r in team.db.execute("SELECT name FROM sqlite_master")}
    for payload in ("m:contacts", "m:groups", f"m:groups:{team.id}", "m:directory:fake:0"):
        assert click(ad, payload, "11") == ("⛔ У вас нет прав.", None)
        with spaces.enter(team):
            assert "главному" in click(core.ADAPTERS["max"], payload)[0]
    assert "Убрать" not in str(follow(ad, click(ad, "m:contacts"), "· 11"))


def test_max_membership_events_precede_marker_and_do_not_store_group_authors(managed, monkeypatch):
    ad, _ = managed
    events = [{"update_type": "bot_added", "chat_id": -11}, {"update_type": "chat_title_changed", "chat_id": -11, "title": "Цех"},
              {"update_type": "bot_added", "chat_id": -22}, {"update_type": "bot_removed", "chat_id": -22}]

    async def call(method, path, **kwargs):
        assert "bot_added" in kwargs["params"]["types"]
        if "marker" not in kwargs["params"]:
            return {"updates": events, "marker": 45}
        raise asyncio.CancelledError

    monkeypatch.setattr(ad, "call", call)
    with pytest.raises(asyncio.CancelledError):
        run(ad.run())
    lookup = AsyncMock(return_value=channels.Check("проверено", -11, "Цех", "admin"))
    monkeypatch.setattr(ad, "check_channel", lookup)
    text, _ = click(ad, "m:groups")
    assert "Цех" in text and "-22" not in text and "-11" in text and "Администратор" in text
    lookup.assert_awaited_once_with("-11")
    assert core.db.execute("SELECT marker FROM max_poll_cursor").fetchone()[0] == 45


def good(address):
    return channels.Check("доступно", int(address), "Группа", "admin")


@pytest.mark.parametrize("mode", ["save", "lost", "renamed"])
def test_multi_select_keeps_existing_groups_and_checks_access(managed, monkeypatch, mode):
    ad, _ = managed
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    team = add_team(ad, "Цех\n-11")
    channels.remember("max", -11, "", "admin")
    channels.remember("max", -22, "Вторая", "admin")
    channels.remember("tg", -22, "Третья", "admin")
    maximum = AsyncMock(side_effect=good)
    telegram = AsyncMock(side_effect=good if mode != "lost" else lambda _: channels.Check("отказ", -22, "", "blocked"))
    monkeypatch.setattr(ad, "check_channel", maximum)
    monkeypatch.setattr(tg.Telegram, "check_channel", telegram)
    initial = follow(ad, click(ad, "m:groups"), "Выбрать пространство", "Цех")
    assert "☑️ MAX · -11" in str(initial)
    assert "Проверить выбор" not in str(initial[1]) and "Обновить права" not in str(initial[1])
    preview = follow(ad, initial, "Вторая", "Третья", "Проверить выбор")
    assert "-11" in preview[0] and "Третья" in preview[0]
    if mode == "renamed":
        core.db.execute("UPDATE workspaces SET name='Новое' WHERE id=?", (team.id,))
        core.db.commit()
    result = follow(ad, preview, "Сохранить")
    assert "устарела" in follow(ad, preview, "Сохранить")[0]
    row = spaces.settings_record(team.id)
    if mode == "save":
        assert "сохранены" in result[0] and row["max_channel"] == "-11,-22" and row["tg_channel"] == "-22"
        assert team.memory["ADAPTERS"]["max"].channel == "-11,-22"
        maximum.assert_awaited_once_with("-22")
        telegram.assert_awaited_once_with("-22")
    else:
        assert row["max_channel"] == "-11" and row["tg_channel"] is None
        assert "устарела" in result[0] if mode == "renamed" else "Не сохранено" in result[0]


def test_create_from_directory_pages_and_max_required(managed, monkeypatch):
    ad, messages = managed
    for i in range(12):
        channels.remember("max", -101 - i, f"Канал {i:02}")
    monkeypatch.setattr(ad, "check_channel", AsyncMock(side_effect=good))
    follow(ad, click(ad, "m:space_add"), "Выбрать группы")
    run(core.on_text(ad, "1", "Новости"))
    initial = messages[-1][1:]
    assert "группу MAX" in initial[0] and "Проверить выбор" not in str(initial[1])
    initial = click(ad, "m:groups:new")
    run(core.on_text(ad, "1", "Новости"))
    screen = follow(ad, messages[-1][1:], "Канал 00", "Далее →", "Канал 10", "Проверить выбор", "Сохранить")
    assert "создано" in screen[0] and "-101,-111" in screen[0]
    assert len(spaces.OPEN) == 1


def test_stale_pagination_after_deletion_and_active_report_only(managed, monkeypatch):
    ad, _ = managed
    first = add_team(ad, "Первое\n-11")
    second = add_team(ad, "Второе\n-22")
    mock = AsyncMock(side_effect=lambda address: channels.Check(address + "🧰" * 1000))
    monkeypatch.setattr(ad, "check_channel", mock)
    page = find(click(ad, "m:channels"), "Далее")
    assert "удалено" in click(ad, confirm(ad, second.id))[0]
    assert "Отчёт устарел" in click(ad, page)[0]
    assert "Второе" not in click(ad, "m:groups")[0]
    mock.reset_mock()
    text = click(ad, "m:channels")[0]
    assert f"Пространство №{first.id} · Первое" in text and "Второе" not in text and "ID — адрес" in text
    mock.assert_awaited_once_with("-11")


def test_telegram_discovery_requires_opt_in_and_respects_webhook(managed, monkeypatch):
    ad, _ = managed
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    assert not discovery.status()
    assert "поиск Telegram" not in str(click(ad, "m:groups")[1])
    follow(ad, click(ad, "m:service"), "Поиск групп Telegram", "Включить поиск")
    assert discovery.status() == "123456"
    bot = SimpleNamespace(get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="active")), get_updates=AsyncMock())
    run(discovery.Discovery().listen(bot, "123456"))
    bot.get_updates.assert_not_called()
    assert discovery.status() == "webhook"
    discovery.configure("123456")
    bot.get_webhook_info.return_value = SimpleNamespace(url="")
    event = SimpleNamespace(chat=SimpleNamespace(id=-33, title="Анонсы", type="channel"),
                            new_chat_member=ChatMemberAdministrator.model_construct(can_post_messages=True))
    bot.get_updates.side_effect = [[SimpleNamespace(my_chat_member=event, update_id=12)], asyncio.CancelledError]
    with pytest.raises(asyncio.CancelledError):
        run(discovery.Discovery().listen(bot, "123456"))
    assert bot.get_updates.await_args.kwargs == {"offset": 13, "timeout": 20, "allowed_updates": ["my_chat_member"]}
    assert "Анонсы" in click(ad, "m:groups")[0]
    follow(ad, click(ad, "m:service"), "Поиск групп Telegram", "Отключить поиск")
    assert not discovery.status()


@pytest.mark.parametrize("entry", ["-11,-22", "-11, -22", "-11 -22", "−11\n−22", "+ -22", "+-22"])
def test_mobile_second_group_keeps_first(managed, entry):
    ad, messages = managed
    team = add_team(ad, "Цех\n-11")
    click(ad, f"m:space_edit:{team.id}:max_channel")
    run(core.on_text(ad, "1", entry))
    result = follow(ad, messages[-1][1:], "Сохранить")
    assert "сохранены" in result[0] and spaces.settings_record(team.id)["max_channel"] == "-11,-22"


def test_membership_change_during_network_prevents_binding(managed, monkeypatch):
    ad, _ = managed
    team = add_team(ad, "Цех\n-11")
    channels.remember("max", -22, "Дополнительная")

    async def check(address):
        channels.max_event({"update_type": "bot_removed", "chat_id": -22})
        return good(address)

    monkeypatch.setattr(ad, "check_channel", check)
    result = follow(ad, click(ad, f"m:groups:{team.id}"), "Дополнительная", "Проверить выбор", "Сохранить")
    assert "Не сохранено" in result[0]
    assert spaces.settings_record(team.id)["max_channel"] == "-11"
    assert core.db.execute("SELECT access FROM directory_chats WHERE address='-22'").fetchone()[0] == "left"


def test_report_invalid_after_rename_and_during_check(managed, monkeypatch):
    ad, _ = managed
    add_team(ad, "Цех\n-11")
    second = add_team(ad, "Доставка\n-22")
    monkeypatch.setattr(ad, "check_channel", AsyncMock(return_value=channels.Check("🧰" * 1000)))
    next_page = find(click(ad, "m:channels"), "Далее")
    core.db.execute("UPDATE workspaces SET name='Склад' WHERE id=?", (second.id,))
    core.db.commit()
    assert "Отчёт устарел" in click(ad, next_page)[0]

    async def change(address):
        core.db.execute("UPDATE workspaces SET state='failed' WHERE id=?", (second.id,))
        core.db.commit()
        return good(address)

    monkeypatch.setattr(ad, "check_channel", change)
    assert "изменились" in click(ad, "m:channels")[0]
    assert "Склад" not in click(ad, "m:channels")[0]


def test_compact_workspace_and_contact_lists(managed):
    ad, messages = managed
    assert "m:unassigned" not in str(click(ad, "m:spaces")[1])
    assert "m:groups:new" not in str(click(ad, "m:space_add")[1])
    team = add_team(ad, "Мастерская\n-101")
    assert "m:groups:new" in str(click(ad, "m:space_add")[1])
    assert f"m:groups:{team.id}" in str(click(ad, f"m:space:{team.id}")[1])
    assert "m:groups:" not in str(click(ad, f"m:space_fields:{team.id}")[1])
    contact(ad)
    assert "Без пространства · 1" in str(click(ad, "m:spaces"))
    follow(ad, click(ad, "m:contacts"), "Поиск")
    run(core.on_text(ad, "1", "77"))
    results = messages[-1][1:]
    assert "Ольга" in str(results[1]) and "🔎 Поиск" not in str(results[1])
    card = follow(ad, results, "Ольга")
    assert "Перевести" not in str(card[1]) and "Убрать" not in str(card[1])
    assert "77" in follow(ad, card, "Результаты поиска")[0]
    confirmation = follow(ad, click(ad, "m:contacts"), "Ольга", "Добавить")
    assert "Мастерская" in confirmation[0] and not spaces.submission_teams("77")
    follow(ad, confirmation, "Подтвердить")
    assert spaces.submission_teams("77") == {team.id: team.name}
    assert "Без пространства" not in str(click(ad, "m:spaces")[1])
    remove = follow(ad, click(ad, "m:contacts"), "Ольга", "Убрать")
    assert "Мастерская" in remove[0] and "Подтвердить" in str(remove[1])
    follow(ad, remove, "К пользователю")
    assert spaces.submission_teams("77") == {team.id: team.name}


def test_shared_group_picker_keeps_first_team_and_shows_only_one_list(managed, monkeypatch):
    ad, _ = managed
    first = add_team(ad, "Мастерская\n-101")
    second = add_team(ad, "Сервис\n-202")
    channels.remember("max", -101, "Новости", "admin")
    monkeypatch.setattr(ad, "check_channel", AsyncMock(side_effect=good))
    picker = click(ad, f"m:groups:{second.id}")
    assert "Новости" not in picker[0] and "Новости" in str(picker[1])
    assert "нескольких пространствах" in picker[0]
    result = follow(ad, picker, "Новости", "Проверить выбор", "Сохранить")
    assert "сохранены" in result[0]
    assert spaces.settings_record(first.id)["max_channel"] == "-101"
    assert spaces.settings_record(second.id)["max_channel"] == "-202,-101"
