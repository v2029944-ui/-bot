import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons, make
from test_review_card_cleanup import ReviewApi
from test_video_and_modes import mp4 as mp4
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import core
import max_actions
import max_queue
import spaces


def press(action, event, mid="m1", uid=1):
    return {"update_type": "message_callback",
            "callback": {"user": {"user_id": uid}, "callback_id": event, "payload": action},
            "message": {"body": {"mid": mid}}}


@pytest.mark.parametrize("suffix", ["", ":screen01"])
def test_pending_actions_coalesce_by_button_and_recipient(suffix):
    action = f"w:5:d:show:3:1{suffix}"
    max_actions.enqueue(press(action, "first"))
    max_actions.enqueue(press(action, "second"))
    max_actions.enqueue(press(action.replace("w:5", "w:6"), "other-team"))
    max_actions.enqueue(press(action.replace(":show:3:", ":show:4:"), "other-post"))
    max_actions.enqueue(press(action, "other-admin", uid=2))
    max_actions.enqueue(press("m:check_llm:screen01", "paid-first"))
    max_actions.enqueue(press("m:check_llm:screen01", "paid-second"))
    max_actions.enqueue(press("m:updgo:screen01", "update-first"))
    max_actions.enqueue(press("m:updgo:screen01", "update-second"))
    queued = [json.loads(row[0])["callback"]["callback_id"]
              for row in core.db.execute("SELECT payload FROM max_actions ORDER BY id")]
    assert queued == ["first", "other-team", "other-post", "other-admin", "paid-first", "update-first"]


def test_paid_check_runs_once_per_status_screen(llm):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        try:
            await adapter.handle(press("m:status", "status"))
            status_mid = f"m{api.n}"
            check = next(b["payload"] for b in buttons(api.messages[status_mid]) if "(платно)" in b["text"])
            await adapter.handle(press(check, "paid-1", status_mid))
            await adapter.handle(press(check, "paid-2", None))
            assert len(llm.calls) == 1
            edited = next(body for _, _, params, body in api.of("PUT") if params["message_id"] == status_mid)
            assert check not in [b["payload"] for b in buttons(edited)]
            await adapter.handle(press("m:status", "reopen"))
            new_mid = f"m{api.n}"
            fresh = next(b["payload"] for b in buttons(api.messages[new_mid]) if "(платно)" in b["text"])
            assert fresh != check
            await adapter.handle(press(fresh, "paid-3", new_mid))
            assert len(llm.calls) == 2
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_repeated_regeneration_from_one_screen_does_not_retry_a_failed_request(llm, png, monkeypatch):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "photo-token"

        monkeypatch.setattr(adapter, "_upload_image", upload)
        try:
            did = await core.submit(adapter, "9", "Мастер", "Описание работы", png)
            card = f"m{api.n}"
            await adapter.handle(press(f"d:redo:{did}:1", "redo-menu", card))
            regen = next(b["payload"] for b in buttons(api.messages[card]) if b["payload"].startswith(f"d:regen:{did}:1:"))
            llm.reply = core.AmbiguousGeneration("Потерян ответ")
            await adapter.handle(press(regen, "first-regen", card))
            await adapter.handle(press(regen, "repeated-regen", card))
            assert len(llm.calls) == 2
            assert core.get(did)["status"] == "pending" and core.get(did)["attempts"] == 1
            remaining = [b["payload"] for b in buttons(api.messages[card])]
            assert regen not in remaining
            assert f"d:back:{did}:1" in remaining
            assert {"type": "image", "payload": {"token": "photo-token"}} in api.messages[card]["attachments"]
        finally:
            await adapter.http.aclose()

    run(scenario())


@pytest.mark.parametrize("action", ["media_add", "media_replace_1"])
def test_repeated_attachment_button_does_not_invalidate_a_video_already_queued(runtime, png, action, monkeypatch):
    root, _ = runtime
    monkeypatch.setattr(type(root), "call", AsyncMock(return_value={}))
    team = spaces.get(create(root)["id"])
    with spaces.enter(team):
        photo = core.save_photo(png)
        team.db.execute("INSERT INTO drafts(id,platform,author_id,photo,post) VALUES(1,'max','9',?,'Черновик')", (photo,))
        team.db.commit()
    button = f"w:{team.id}:d:{action}:1:1:screen01"
    material = {"update_type": "message_created", "message": {
        "sender": {"user_id": 11}, "recipient": {"chat_type": "dialog"},
        "body": {"mid": "video-input", "attachments": [{"type": "video", "payload": {"token": "video-token"}}]},
    }}

    async def scenario():
        await root._handle_limited(press(button, "input", uid=11))
        await root._handle_limited(material)
        await root._handle_limited(press(button, "input-again", uid=11))
        rows = core.db.execute("SELECT * FROM max_actions ORDER BY id").fetchall()
        assert len(rows) == 2
        commands = max_actions.Worker(root)
        for row in rows:
            core.db.execute("UPDATE max_actions SET state='processing' WHERE id=?", (row["id"],))
            core.db.commit()
            await commands.process(row)
        queued = core.db.execute("SELECT payload FROM max_actions WHERE state='handoff'").fetchone()[0]
        message = json.loads(queued)["message"]
        assert message["_space"] == team.id and message["_media_edit"]["did"] == 1
        with spaces.enter(team):
            assert message["_media_edit"] == core.WAITING_MEDIA[("max", "11")]

    run(scenario())


def test_repeated_clicks_leave_one_action_and_video_reaches_max_through_the_queue(mp4, llm, monkeypatch):
    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        monkeypatch.setattr(core, "MAX_VIDEO_INPUT_BYTES", len(mp4) + 1024)
        client = httpx.AsyncClient
        downloads, uploads = [], []

        async def handler(request):
            url = request.url
            if url.host == "cdn.invalid":
                assert "authorization" not in request.headers
                downloads.append(url.path)
                if url.path == "/large":
                    return httpx.Response(200, headers={"content-length": str(core.MAX_VIDEO_INPUT_BYTES + 1)})
                if url.path == "/smaller":
                    return httpx.Response(302, headers={"location": "/ready.mp4"})
                assert url.path == "/ready.mp4"
                return httpx.Response(200, content=mp4)
            if url.host == "upload.invalid":
                uploads.append(await request.aread())
                assert "authorization" not in request.headers
                return httpx.Response(200, json={"token": "uploaded-video"})
            if request.method == "GET" and url.path == "/videos/video-token":
                return httpx.Response(200, json={"urls": {"mp4_1080": "https://cdn.invalid/large",
                                                         "mp4_480": "https://cdn.invalid/smaller"}})
            if request.method == "POST" and url.path == "/uploads":
                assert url.params["type"] == "video"
                return httpx.Response(200, json={"url": "https://upload.invalid/file"})
            return await api.handler(request)

        await adapter.http.aclose()
        transport = httpx.MockTransport(handler)
        adapter.http = client(base_url="https://max.invalid", transport=transport)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
        try:
            for n in range(6):
                await adapter._handle_limited(press("d:show:99999:1:screen01", f"repeat-{n}"))
            await adapter._handle_limited({"update_type": "message_created", "message": {
                "sender": {"user_id": 1, "name": "Мастер"}, "recipient": {"chat_type": "dialog"},
                "body": {"mid": "video-input", "text": "Проверили форсунку на стенде", "attachments": [
                    {"type": "video", "payload": {"token": "video-token", "url": "https://ignored.invalid/"}},
                ]},
            }})
            rows = core.db.execute("SELECT * FROM max_actions ORDER BY id").fetchall()
            assert len(rows) == 2
            commands = max_actions.Worker(adapter)
            for row in rows:
                core.db.execute("UPDATE max_actions SET state='processing' WHERE id=?", (row["id"],))
                core.db.commit()
                await commands.process(row)
            media = core.db.execute("SELECT * FROM max_actions WHERE state='handoff'").fetchone()
            core.db.execute("UPDATE max_actions SET state='handoff_processing' WHERE id=?", (media["id"],))
            core.db.commit()
            await commands.process_handoff(media)
            assert await max_queue.Worker(adapter).process_once()
            assert core.db.execute("SELECT state FROM max_inbox").fetchone()[0] == "done"
            draft = core.db.execute("SELECT video,status FROM drafts").fetchone()
            assert draft["status"] == "pending"
            assert downloads == ["/large", "/smaller", "/ready.mp4"]
            assert len(uploads) == 1 and Path(draft["video"]).read_bytes() in uploads[0]
            assert any({"type": "video", "payload": {"token": "uploaded-video"}} in body["attachments"]
                       for _, _, _, body in api.of("POST"))
        finally:
            await adapter.http.aclose()

    run(scenario())
