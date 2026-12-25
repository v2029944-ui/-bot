from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import ChatFullInfo, ChatMemberAdministrator, ChatMemberMember, ChatPermissions
from conftest import run
from test_workspace_settings import create, preview, seed_service_only
from test_workspace_settings import runtime as runtime

import core
import max_
import spaces
import tg


@pytest.mark.parametrize("mode", ["success", "uncertain", "changed"])
def test_multiple_groups_are_pinned_and_isolated(runtime, monkeypatch, png, llm, mode):
    ad, messages = runtime
    seed_service_only()
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    first = create(ad, 11, "-101, -102", "-201, -202")
    second = create(ad, 22, "-101", "-201")
    assert first["id"] != second["id"]
    calls = []

    async def publish(sender, *args, **kwargs):
        calls.append((spaces.active_id(), sender.channel))
        if len(calls) == 2 and mode == "uncertain":
            raise TimeoutError()

    monkeypatch.setattr(max_.Max, "send_for_approval", AsyncMock())
    monkeypatch.setattr(max_.Max, "publish", publish)
    monkeypatch.setattr(tg.Telegram, "publish", publish)
    with spaces.enter(spaces.get(first["id"])):
        mx = core.ADAPTERS["max"]
        did = run(core.submit(mx, "11", "Автор", "Описание", png))
        run(core.on_action(mx, "1", "ok", did, 1))
        assert all(ch in messages[-1][1] for ch in ("-101", "-102", "-201", "-202"))
        if mode == "changed":
            mx.channel = "-101,-103"
            assert not run(core.on_action(mx, "1", "okyes", did, 1))[0]
            assert not calls
            return
        done = run(core.on_action(mx, "1", "okyes", did, 1))[0]
        if mode == "uncertain":
            assert not done
            assert core._parse_marks(core.get(did)["published_to"]) == {"max": "done", "max_2": "unknown"}
            run(core.on_action(mx, "1", "okyes", did, 1))
            assert len(calls) == 2
            assert "seen_max_2" in str(messages[-1])
            run(core.on_action(mx, "1", "seen_max_2", did, 1))
            done = run(core.on_action(mx, "1", "okyes", did, 1))[0]
        assert done
        assert mx.channel == "-101,-102"
        assert core.ADAPTERS["tg"].channel == "-201,-202"
    assert calls == [(first["id"], c) for c in ("-101", "-102", "-201", "-202")]
    with spaces.enter(spaces.get(second["id"])):
        assert not core.get(did)
        assert core.ADAPTERS["max"].channel == "-101"


def test_lists_normalize_aliases_and_check_every_destination(runtime, monkeypatch):
    ad, messages = runtime
    seed_service_only()
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(tg.Telegram, "resolve_channel_id", AsyncMock(return_value="-201"))
    assert create(ad, 11, "-101", "@group_name,-201") is None
    assert "одной группы" in messages[-1][1]
    first = create(ad, 11, "-101", "@group_name, -202")
    assert first["tg_channel"] == "-201,-202"
    second = create(ad, 22, "-101,-102", "-203")
    assert second["state"] == "ready"
    maximum = AsyncMock(return_value="MAX")
    telegram = AsyncMock(return_value=("TG", None))
    monkeypatch.setattr(max_.Max, "check_channel", maximum)
    monkeypatch.setattr(tg.Telegram, "check_channel", telegram)
    text, _ = run(core.on_menu(ad, "1", "m:channels"))
    assert "пространств: 2" in text
    assert sorted(c.args[0] for c in maximum.await_args_list) == ["-101", "-101", "-102"]
    assert sorted(c.args[0] for c in telegram.await_args_list) == ["-201", "-202", "-203"]


def test_service_checks_all_workspaces_except_archived_and_management_only(runtime, monkeypatch):
    adapter, messages = runtime
    seed_service_only()
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    first = create(adapter, 11, -101, "-100123")["id"]
    # Keep a username from before new bindings were saved by numeric ID.
    spaces.root().db.execute("UPDATE workspaces SET tg_channel='@first_channel' WHERE id=?", (first,))
    spaces.root().db.commit()
    spaces.get(first).memory["ADAPTERS"]["tg"].channel = "@first_channel"
    second = create(adapter, 22, -102)["id"]
    archived = create(adapter, 33, -103)["id"]
    _, rows = run(core.on_menu(adapter, "1", f"m:space_archive:{archived}"))
    assert "перемещено в архив" in run(core.on_menu(adapter, "1", rows[0][0][1]))[0]
    spaces.select_for_user("1", second)
    _, rows = run(core.on_menu(adapter, "1", f"m:space:{first}"))
    assert all("Проверить каналы" not in label for row in rows for label, _ in row)
    _, rows = run(core.on_menu(adapter, "1", "m:service"))
    button = next((payload for row in rows for label, payload in row if "Проверить каналы" in label), None)
    assert button is not None

    api_calls = []

    async def max_api(self, method, path, **kwargs):
        api_calls.append((method, path))
        if path == "/answers":
            return {"success": True}
        if path.endswith("/members/me"):
            return {"is_admin": True, "is_owner": False, "permissions": ["read_all_messages", "write"]}
        return {"chat_id": int(path.rsplit("/", 1)[-1]), "title": "MAX команды", "status": "active", "type": "channel"}

    chat = ChatFullInfo.model_construct(id=-100123, title="Telegram команды", type="channel")
    member = ChatMemberAdministrator.model_construct(can_post_messages=False)
    bot = spaces.get(first).memory["ADAPTERS"]["tg"].bot
    get_chat = AsyncMock(return_value=chat)
    get_chat_member = AsyncMock(return_value=member)
    monkeypatch.setattr(max_.Max, "call", max_api)
    monkeypatch.setattr(bot, "get_chat", get_chat)
    monkeypatch.setattr(bot, "get_chat_member", get_chat_member)
    monkeypatch.setattr(bot, "send_message", AsyncMock(side_effect=AssertionError("posting during channel check")))

    run(adapter.handle({"update_type": "message_callback", "callback": {
        "callback_id": "channel-check", "user": {"user_id": 1}, "payload": f"w:0:{button}",
    }}))
    uid, text, rows = messages[-1]
    assert uid == "1"
    assert "MAX команды" in text and "-101" in text and "write" in text
    assert "Telegram команды" in text and "-100123" in text and "нет права публикации" in text
    assert "Компания 11" in text and "Компания 22" in text and "Компания 33" not in text
    assert "Telegram: не подключён" in text
    assert "m:service" in {payload for row in rows for _, payload in row}
    assert sorted(api_calls) == sorted([
        ("POST", "/answers"),
        ("GET", "/chats/-101"), ("GET", "/chats/-101/members/me"),
        ("GET", "/chats/-102"), ("GET", "/chats/-102/members/me"),
    ])
    assert get_chat.await_args.args == ("@first_channel",)
    assert get_chat_member.await_args.args == (-100123, 123456)


@pytest.mark.parametrize(("existing", "incoming"), [("-100123", "@channel_news"), ("@channel_news", "-100123")])
def test_telegram_creation_allows_same_chat_with_different_address(runtime, monkeypatch, existing, incoming):
    adapter, _ = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    get_chat = AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123))
    monkeypatch.setattr(Bot, "get_chat", get_chat)
    first = create(adapter, 11, -101, "-100123")["id"]
    if existing.startswith("@"):
        spaces.root().db.execute("UPDATE workspaces SET tg_channel=? WHERE id=?", (existing, first))
        spaces.root().db.commit()
    assert create(adapter, 22, -102, incoming)["tg_channel"] == "-100123"
    assert get_chat.await_count == int(incoming.startswith("@"))


def test_telegram_edits_save_id_and_allow_another_spaces_alias(runtime, monkeypatch):
    adapter, _ = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(Bot, "get_chat", AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123)))
    first = create(adapter, 11, -101, "@channel_news")["id"]
    second = create(adapter, 22, -102)["id"]
    assert spaces.settings_record(first)["tg_channel"] == "-100123"
    confirm = preview(adapter, second, "Компания 22\n22\n-102\n@alias_news")
    text, _ = run(core.on_menu(adapter, "1", confirm))
    assert "сохранены" in text
    assert spaces.settings_record(second)["tg_channel"] == "-100123"

    run(core.on_menu(adapter, "1", preview(adapter, first, "Компания 11\n11\n-101\n-")))
    confirm = preview(adapter, second, "Компания 22\n22\n-102\n@alias_news")
    assert "сохранены" in run(core.on_menu(adapter, "1", confirm))[0]
    assert spaces.settings_record(second)["tg_channel"] == "-100123"
    assert spaces.get(second).memory["ADAPTERS"]["tg"].channel == "-100123"


def test_restore_and_channel_diagnostics_detect_existing_telegram_alias(runtime, monkeypatch):
    adapter, _ = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(max_.Max, "check_channel", AsyncMock(return_value="MAX подключён"))
    get_chat = AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123, title="Новости", type="channel"))
    monkeypatch.setattr(Bot, "get_chat", get_chat)
    monkeypatch.setattr(Bot, "get_chat_member", AsyncMock(return_value=ChatMemberAdministrator.model_construct()))
    first = create(adapter, 11, -101, "-100123")["id"]
    second = create(adapter, 22, -102, "-100124")["id"]
    db = spaces.root().db
    db.execute("UPDATE workspaces SET tg_channel='@channel_news' WHERE id=?", (second,))
    db.commit()
    text, _ = run(core.on_menu(adapter, "1", "m:channels"))
    assert f"также подключена в пространстве №{second}" in text
    assert get_chat.await_count == 2  # the checks reuse the resolved IDs to report duplicates

    _, rows = run(core.on_menu(adapter, "1", f"m:space_archive:{second}"))
    assert "перемещено в архив" in run(core.on_menu(adapter, "1", rows[0][0][1]))[0]
    _, rows = run(core.on_menu(adapter, "1", f"m:space_restore:{second}"))
    run(core.on_menu(adapter, "1", rows[0][0][1]))
    assert not spaces.archived_record(second)
    assert spaces.settings_record(second)["tg_channel"] == spaces.settings_record(first)["tg_channel"]


@pytest.mark.parametrize("case", ["owner", "wrong_context", "empty", "legacy", "stale"])
def test_stale_or_unauthorized_channel_checks_make_no_requests(runtime, monkeypatch, case):
    adapter, _ = runtime
    api = AsyncMock(side_effect=AssertionError("unauthorized network request"))
    monkeypatch.setattr(max_.Max, "call", api)
    if case == "owner":
        space = spaces.get(create(adapter)["id"])
        with spaces.enter(space):
            text, _ = run(core.on_menu(space.memory["ADAPTERS"]["max"], "11", "m:channels"))
        assert "главный" in text
    elif case == "wrong_context":
        space = spaces.get(create(adapter)["id"])
        with spaces.enter(space):
            text, _ = run(core.on_menu(space.memory["ADAPTERS"]["max"], "1", "m:channels"))
        assert "главный" in text
    elif case == "empty":
        seed_service_only()
        text, _ = run(core.on_menu(adapter, "1", "m:channels"))
        assert "Нет рабочих пространств" in text
    elif case == "legacy":
        text, rows = run(core.on_menu(adapter, "1", "m:space_check:0"))
        assert "Обслуживание" in text and rows == [[("Проверить все каналы", "w:0:m:channels")]]
    else:
        text, _ = run(core.on_menu(adapter, "1", "m:channels:stale:1"))
        assert "Отчёт устарел" in text
    api.assert_not_awaited()


def test_max_chat_details_survive_a_failed_membership_lookup(runtime, monkeypatch):
    adapter, _ = runtime
    assert create(adapter)

    async def max_api(self, method, path, **kwargs):
        if path.endswith("/members/me"):
            raise httpx.ReadTimeout("dummy secret")
        return {"chat_id": int(path.rsplit("/", 1)[-1]), "title": "Рабочая группа", "status": "active", "type": "chat"}

    monkeypatch.setattr(max_.Max, "call", max_api)
    telegram_check = AsyncMock(side_effect=AssertionError("unconfigured Telegram"))
    monkeypatch.setattr(tg.Telegram, "__init__", telegram_check)
    text, _ = run(core.on_menu(adapter, "1", "m:channels"))
    assert "Рабочая группа" in text and "-101" in text
    assert "№0 · Основное" in text
    assert "не удалось проверить права" in text.lower()
    assert "Telegram: не подключён" in text
    assert "dummy secret" not in text
    telegram_check.assert_not_called()


def test_malformed_max_permissions_get_reported_as_unknown(runtime, monkeypatch):
    adapter, _ = runtime
    seed_service_only()
    assert create(adapter)
    monkeypatch.setattr(max_.Max, "call", AsyncMock(side_effect=[
        {"chat_id": -101, "title": "Канал", "status": "active", "type": "channel"},
        {"is_admin": True, "is_owner": False, "permissions": [{"nested": "value"}, "\n" * 4000]},
    ]))

    text, _ = run(core.on_menu(adapter, "1", "m:channels"))
    assert "MAX не сообщил право публикации" in text
    assert "nested" not in text
    assert len(text) < 1000


def test_telegram_group_shows_reported_and_missing_media_permissions(runtime, monkeypatch):
    adapter, _ = runtime
    seed_service_only()
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    sid = create(adapter, telegram="-100123")["id"]
    monkeypatch.setattr(max_.Max, "call", AsyncMock(side_effect=httpx.ReadTimeout("unreachable")))
    bot = spaces.get(sid).memory["ADAPTERS"]["tg"].bot
    chat = ChatFullInfo.model_construct(
        id=-100123, title="Группа", type="supergroup",
        permissions=ChatPermissions(can_send_messages=True, can_send_photos=False),
    )
    monkeypatch.setattr(bot, "get_chat", AsyncMock(return_value=chat))
    monkeypatch.setattr(bot, "get_chat_member", AsyncMock(return_value=ChatMemberMember.model_construct()))

    text, _ = run(core.on_menu(adapter, "1", "m:channels"))
    assert "MAX (ID -101): не удалось" in text
    assert "текст — да, фото — нет, видео — нет данных" in text


def test_channel_report_pages_reuse_results_and_survive_one_failed_check(runtime, monkeypatch):
    adapter, _ = runtime
    seed_service_only()
    for owner, channel in ((11, -101), (22, -102), (33, -103)):
        assert create(adapter, owner, channel)

    async def report(channel):
        if channel == "-102":
            raise TimeoutError
        return f"{channel} " + "🧰" * 1000

    checked = AsyncMock(side_effect=report)
    monkeypatch.setattr(adapter, "check_channel", checked)
    text, rows = run(core.on_menu(adapter, "1", "m:channels"))
    assert "страница 1 из 2" in text and "Компания 11" in text
    assert "Компания 22" in text and "MAX: не удалось проверить канал" in text
    assert len(text.encode("utf-16-le")) // 2 <= 4000
    next_page = next(payload for row in rows for label, payload in row if "Далее" in label)
    text, _ = run(core.on_menu(adapter, "1", next_page))
    assert "страница 2 из 2" in text and "Компания 33" in text
    assert checked.await_count == 3
