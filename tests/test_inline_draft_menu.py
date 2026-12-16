import json

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons, make
from test_video_and_modes import mp4 as mp4

import comparison
import core
import ops


def test_change_length_and_back_replace_buttons_under_post(monkeypatch, png, llm):
    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "photo-token"

        monkeypatch.setattr(adapter, "_upload_image", upload)
        did = await core.submit(adapter, "9", "Анна", "Описание работы", png)
        # Последняя доставка получателю — исходный пост.
        original = api.of("POST")[-1][3]
        mid = f"m{api.n}"
        count = len(api.of("POST"))
        for action, expected in [("change", "redo"), ("length", "len_short"), ("back", "ok")]:
            await adapter.on_callback({"user": {"user_id": 1}, "callback_id": action,
                                       "payload": f"d:{action}:{did}:1", "message": {"body": {"mid": mid}}})
            edit = api.of("PUT")[-1]
            assert edit[2]["message_id"] == mid
            assert api.messages[mid]["text"] == original["text"]
            assert "text" not in edit[3]
            assert any(b["payload"].split(":")[:4] == ["d", expected, str(did), "1"] for b in buttons(edit[3]))
            assert edit[3]["attachments"][0] == original["attachments"][0]
        assert len(api.of("POST")) == count and not api.of("DELETE")
        await adapter.http.aclose()
    run(scenario())


@pytest.mark.parametrize("compare", [False, True])
@pytest.mark.parametrize("video", [False, True])
def test_attachment_panel_updates_same_card_and_restores_approval_buttons(monkeypatch, png, mp4, llm, compare, video):
    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "photo-token"

        monkeypatch.setattr(adapter, "_upload_image", upload)
        monkeypatch.setattr(adapter, "_upload_video", upload)
        monkeypatch.setattr(core, "PROVIDER", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", "test-direct-only")
        if compare:
            ops.set_setting("model_comparison", json.dumps({"enabled": True, "models": ["gpt-4.1-mini", "gpt-4o-mini"]}))
            llm.reply = lambda system, text: "Пост от " + comparison.MODEL.get()
        did = await core.submit(adapter, "9", "Анна", "Описание работы", mp4 if video else png,
                                kind="video" if video else "photo")
        mid = f"m{api.n}"
        original = api.of("POST")[-1][3]
        approval_buttons = buttons(original)
        assert any(b["payload"] == f"d:video_analysis:{did}:1" for b in approval_buttons) == video
        count = len(api.of("POST"))

        async def click(action):
            payload = f"d:{action}:{did}:1"
            assert any(b["payload"] == payload for b in buttons(api.messages[mid]))
            await adapter.on_callback({"user": {"user_id": 1}, "callback_id": action,
                                       "payload": payload, "message": {"body": {"mid": mid}}})
            edit = api.of("PUT")[-1]
            assert edit[2]["message_id"] == mid and "text" not in edit[3]
            assert api.messages[mid]["text"] == original["text"]
            assert edit[3]["attachments"][0] == original["attachments"][0]

        if not compare:
            await click("change")
        await click("media_open_1" if compare else "media_open")
        panel = {":".join(b["payload"].split(":")[:4]) for b in buttons(api.messages[mid])}
        assert {f"d:{action}:{did}:1" for action in ("media_add", "media_replace_1", "media_remove_1")} <= panel
        open_action = "media_open_1" if compare else "media_open"
        await click(f"{open_action}_turn_1")
        assert {b["payload"] for b in buttons(api.messages[mid]) if b["payload"].startswith("d:")} >= {
            f"d:media_{direction}_1:{did}:1" for direction in ("left", "right", "half")
        }
        await click(open_action)
        await click("media_back_1" if compare else "back")
        assert buttons(api.messages[mid]) == approval_buttons
        assert len(api.of("POST")) == count and not api.of("DELETE")
        await adapter.http.aclose()
    run(scenario())


def test_attachment_panel_does_not_send_a_new_menu_if_card_is_gone(monkeypatch, png, llm):
    class DeletedCardApi(Api):
        async def handler(self, request):
            if request.method == "PUT" and request.url.params.get("message_id") not in self.messages:
                return httpx.Response(404, json={"code": "not_found", "message": "Message not found"})
            return await super().handler(request)

    async def scenario():
        api = DeletedCardApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "photo-token"

        monkeypatch.setattr(adapter, "_upload_image", upload)
        did = await core.submit(adapter, "9", "Анна", "Описание работы", png)
        mid = f"m{api.n}"
        del api.messages[mid]
        count = len(api.of("POST"))
        await adapter.on_callback({"user": {"user_id": 1}, "callback_id": "media_open",
                                   "payload": f"d:media_open:{did}:1", "message": {"body": {"mid": mid}}})
        new = api.of("POST")[count:]
        assert len(new) == 1 and "Откройте карточку через «На проверке»" in new[0][3]["text"]
        assert all(not b["payload"].startswith("d:") for b in buttons(new[0][3]))
        await adapter.http.aclose()
    run(scenario())
