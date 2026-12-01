from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import ChatFullInfo, ChatMemberAdministrator, ChatMemberMember, ChatPermissions
from conftest import run
from test_workspace_settings import create, preview
from test_workspace_settings import runtime as runtime

import core
import max_
import spaces
import tg


def test_card_checks_only_the_selected_workspace_channels(runtime, monkeypatch):
    adapter, messages = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    first = create(adapter, 11, -101, "-100123")["id"]
    # Keep a username from before new bindings were saved by numeric ID.
    spaces.root().db.execute("UPDATE workspaces SET tg_channel='@first_channel' WHERE id=?", (first,))
    spaces.root().db.commit()
    spaces.get(first).memory["ADAPTERS"]["tg"].channel = "@first_channel"
    second = create(adapter, 22, -102)["id"]
    spaces.select_for_user("1", second)
    _, rows = run(core.on_menu(adapter, "1", f"m:space:{first}"))
    button = next((payload for row in rows for label, payload in row if "Проверить каналы" in label), None)
    assert button is not None

    api_calls = []

    async def max_api(self, method, path, **kwargs):
        api_calls.append((method, path))
        if path == "/answers":
            return {"success": True}
        if path.endswith("/members/me"):
            return {"is_admin": True, "is_owner": False, "permissions": ["read_all_messages", "write"]}
        return {"chat_id": -101, "title": "MAX команды", "status": "active", "type": "channel"}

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
    assert f"m:space:{first}" in {payload for row in rows for _, payload in row}
    assert api_calls == [("POST", "/answers"), ("GET", "/chats/-101"), ("GET", "/chats/-101/members/me")]
    assert get_chat.await_args.args == ("@first_channel",)
    assert get_chat_member.await_args.args == (-100123, 123456)


@pytest.mark.parametrize(("existing", "incoming"), [("-100123", "@channel_news"), ("@channel_news", "-100123")])
def test_telegram_creation_rejects_same_chat_with_different_address(runtime, monkeypatch, existing, incoming):
    adapter, messages = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    get_chat = AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123))
    monkeypatch.setattr(Bot, "get_chat", get_chat)
    first = create(adapter, 11, -101, "-100123")["id"]
    if existing.startswith("@"):
        spaces.root().db.execute("UPDATE workspaces SET tg_channel=? WHERE id=?", (existing, first))
        spaces.root().db.commit()
    assert create(adapter, 22, -102, incoming) is None
    assert f"уже используется в пространстве №{first}" in messages[-1][1]
    get_chat.assert_awaited_once_with("@channel_news")


def test_telegram_edits_save_id_and_reject_another_spaces_alias(runtime, monkeypatch):
    adapter, _ = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(Bot, "get_chat", AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123)))
    first = create(adapter, 11, -101, "@channel_news")["id"]
    second = create(adapter, 22, -102)["id"]
    assert spaces.settings_record(first)["tg_channel"] == "-100123"
    confirm = preview(adapter, second, "Компания 22\n22\n-102\n@alias_news")
    text, _ = run(core.on_menu(adapter, "1", confirm))
    assert f"уже используется в пространстве №{first}" in text
    assert spaces.settings_record(second)["tg_channel"] is None

    run(core.on_menu(adapter, "1", preview(adapter, first, "Компания 11\n11\n-101\n-")))
    confirm = preview(adapter, second, "Компания 22\n22\n-102\n@alias_news")
    assert "сохранены" in run(core.on_menu(adapter, "1", confirm))[0]
    assert spaces.settings_record(second)["tg_channel"] == "-100123"
    assert spaces.get(second).memory["ADAPTERS"]["tg"].channel == "-100123"


def test_restore_and_channel_diagnostics_detect_existing_telegram_alias(runtime, monkeypatch):
    adapter, _ = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(max_.Max, "check_channel", AsyncMock(return_value="MAX подключён"))
    monkeypatch.setattr(tg.Telegram, "check_channel", AsyncMock(return_value="Telegram подключён"))
    monkeypatch.setattr(Bot, "get_chat", AsyncMock(return_value=ChatFullInfo.model_construct(id=-100123)))
    first = create(adapter, 11, -101, "-100123")["id"]
    second = create(adapter, 22, -102, "-100124")["id"]
    db = spaces.root().db
    db.execute("UPDATE workspaces SET tg_channel='@channel_news' WHERE id=?", (second,))
    db.commit()
    text, _ = run(core.on_menu(adapter, "1", f"m:space_check:{first}"))
    assert f"уже используется в пространстве №{second}" in text

    _, rows = run(core.on_menu(adapter, "1", f"m:space_archive:{second}"))
    assert "перемещено в архив" in run(core.on_menu(adapter, "1", rows[0][0][1]))[0]
    _, rows = run(core.on_menu(adapter, "1", f"m:space_restore:{second}"))
    assert f"уже используется в пространстве №{first}" in run(core.on_menu(adapter, "1", rows[0][0][1]))[0]
    assert spaces.archived_record(second)


@pytest.mark.parametrize("case", ["owner", "wrong_context", "disabled_root", "unknown_sid", "malformed_sid"])
def test_stale_or_unauthorized_channel_checks_make_no_requests(runtime, monkeypatch, case):
    adapter, _ = runtime
    sid = create(adapter)["id"]
    api = AsyncMock(side_effect=AssertionError("unauthorized network request"))
    monkeypatch.setattr(max_.Max, "call", api)
    if case == "owner":
        text, _ = run(core.on_menu(adapter, "11", f"m:space_check:{sid}"))
        assert "прав" in text or "главный" in text
    elif case == "wrong_context":
        space = spaces.get(sid)
        with spaces.enter(space):
            text, _ = run(core.on_menu(space.memory["ADAPTERS"]["max"], "1", f"m:space_check:{sid}"))
        assert "главный" in text
    elif case == "disabled_root":
        core.db.execute("INSERT INTO settings(key,value) VALUES('root_management_only','1')")
        core.db.commit()
        text, _ = run(core.on_menu(adapter, "1", "m:space_check:0"))
        assert "служебном режиме" in text
    else:
        target = "99999999" if case == "unknown_sid" else f"{sid}:extra"
        text, _ = run(core.on_menu(adapter, "1", f"m:space_check:{target}"))
        assert "не найдено" in text
    api.assert_not_awaited()


def test_max_chat_details_survive_a_failed_membership_lookup(runtime, monkeypatch):
    adapter, _ = runtime
    sid = create(adapter)["id"]

    async def max_api(self, method, path, **kwargs):
        if path.endswith("/members/me"):
            raise httpx.ReadTimeout("dummy secret")
        return {"chat_id": -101, "title": "Рабочая группа", "status": "active", "type": "chat"}

    monkeypatch.setattr(max_.Max, "call", max_api)
    telegram_check = AsyncMock(side_effect=AssertionError("unconfigured Telegram"))
    monkeypatch.setattr(tg.Telegram, "__init__", telegram_check)
    text, _ = run(core.on_menu(adapter, "1", f"m:space_check:{sid}"))
    assert "Рабочая группа" in text and "-101" in text
    assert "не удалось проверить права" in text.lower()
    assert "Telegram: не подключён" in text
    assert "dummy secret" not in text
    telegram_check.assert_not_called()


def test_malformed_max_permissions_get_reported_as_unknown(runtime, monkeypatch):
    adapter, _ = runtime
    sid = create(adapter)["id"]
    monkeypatch.setattr(max_.Max, "call", AsyncMock(side_effect=[
        {"chat_id": -101, "title": "Канал", "status": "active", "type": "channel"},
        {"is_admin": True, "is_owner": False, "permissions": [{"nested": "value"}, "\n" * 4000]},
    ]))

    text, _ = run(core.on_menu(adapter, "1", f"m:space_check:{sid}"))
    assert "MAX не сообщил право публикации" in text
    assert "nested" not in text
    assert len(text) < 1000


def test_telegram_group_shows_reported_and_missing_media_permissions(runtime, monkeypatch):
    adapter, _ = runtime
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

    text, _ = run(core.on_menu(adapter, "1", f"m:space_check:{sid}"))
    assert "MAX (ID -101): не удалось" in text
    assert "текст — да, фото — нет, видео — нет данных" in text
