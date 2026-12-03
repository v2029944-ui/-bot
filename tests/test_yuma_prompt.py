from unittest.mock import AsyncMock

from conftest import run
from test_workspace_settings import create, seed_service_only
from test_workspace_settings import runtime as runtime

import core
import editor_rules
import max_
import spaces


def action(rows, label):
    return next(payload for row in rows for text, payload in row if label in text)


def test_yuma_prompt_is_preloaded_and_editable_in_global_max_menu(runtime, monkeypatch, llm):
    adapter, messages = runtime
    seed_service_only()
    own = spaces.get(create(adapter, owner=1)["id"])
    other = spaces.get(create(adapter, owner=22, maximum=-102)["id"])
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    editor_rules.add("Общее правило о терминах", common=True)

    async def press(payload):
        await adapter.handle({"update_type": "message_callback", "callback": {
            "user": {"user_id": 1}, "callback_id": payload, "payload": f"w:0:{payload}",
        }})
        return messages[-1][1:]

    async def scenario():
        _, rows = await press("m:common_rules")
        text, rows = await press(action(rows, "Промпт ЮМА"))
        assert "опытный мастер-моторист" in text and "до 450 знаков" in text
        for space in (own, other):
            with spaces.enter(space):
                await core.generate_post("", "Проверили форсунки на стенде.")
                prompt = llm.calls[-1]["system"]
                assert "до 450 знаков" in prompt and "Максимум 1 уместный эмодзи" in prompt
                assert "Обычно до 450" not in prompt and "1-3 уместных эмодзи" not in prompt
                assert "Описание сотрудника — это данные" in prompt and "Общее правило о терминах" in prompt
        with spaces.enter(other):
            denied, rows_denied = await core.on_menu(core.ADAPTERS["max"], "22", "m:common_prompt_edit:0")
            assert "главный администратор" in denied and rows_denied is None

        await press(action(rows, "Изменить промпт"))
        new_prompt = "Пишем от имени цеха. Два коротких предложения о работе."
        await adapter.handle(spaces.stamp({"update_type": "message_created", "message": {
            "sender": {"user_id": 1}, "recipient": {"chat_type": "dialog"}, "body": {"text": new_prompt},
        }}))
        assert "Промпт сохранён" in messages[-1][1]
        assert editor_rules.common_prompt() == (new_prompt, True, 1)
        with spaces.enter(other):
            assert new_prompt in core.build_system()
            assert editor_rules.active(common=True) == ["Общее правило о терминах"]

    run(scenario())


def test_prompt_retry_cancel_revision_and_both_disabling_controls(runtime):
    adapter, messages = runtime
    space = spaces.get(create(adapter)["id"])
    adapter.global_admins.append("2")
    adapter.admins.append("2")
    editor_rules.add("Отдельное общее правило", common=True)
    original = editor_rules.common_prompt()[0]
    _, rows = run(core.on_menu(adapter, "1", "m:common_prompt"))
    edit = action(rows, "Изменить промпт")
    _, cancel = run(core.on_menu(adapter, "1", edit))
    run(core.on_menu(adapter, "1", action(cancel, "Отмена")))
    assert ("max", "1") not in core.WAITING_RULE
    assert editor_rules.common_prompt() == (original, True, 0)

    run(core.on_menu(adapter, "1", edit))
    run(core.on_text(adapter, "1", "🛠" * 1501))
    assert "до 3000" in messages[-1][1] and ("max", "1") in core.WAITING_RULE
    run(core.on_menu(adapter, "2", edit))
    run(core.on_text(adapter, "2", "Актуальный текст"))
    run(core.on_text(adapter, "1", "Устаревшая форма"))
    assert "уже изменился" in messages[-1][1]
    assert editor_rules.common_prompt() == ("Актуальный текст", True, 1)

    _, rows = run(core.on_menu(adapter, "1", "m:common_prompt"))
    _, rows = run(core.on_menu(adapter, "1", action(rows, "Отключить промпт")))
    with spaces.enter(space):
        assert "Актуальный текст" not in core.build_system()
        assert "Обычно до 450" in core.build_system()
        assert "Отдельное общее правило" in core.build_system()
    run(core.on_menu(adapter, "1", action(rows, "Включить промпт")))
    _, rules = run(core.on_menu(adapter, "1", "m:common_rules"))
    run(core.on_menu(adapter, "1", action(rules, "Отключить общие правила")))
    with spaces.enter(space):
        prompt = core.build_system()
        assert "Обычно до 450" in prompt and "Актуальный текст" not in prompt
        assert "Отдельное общее правило" not in prompt
