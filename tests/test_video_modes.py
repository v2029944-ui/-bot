"""Режимы разбора видео, очередь и кнопки MAX. Все провайдеры подменены."""
import asyncio
import json
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons
from test_durable_queue import adapter as adapter
from test_durable_queue import event, inbox
from test_openai_direct import ASTRA, CLIENT, button, choose
from test_openai_direct import dual as dual
from test_video_analysis import run_button
from test_video_and_modes import mp4 as mp4
from test_workspace_settings import MAX_SEND_MENU, create, seed_service_only
from test_workspace_settings import runtime as runtime

import core
import max_
import max_queue
import resources
import spaces
from services import openai_direct, video_analysis


def pick(adapter, option, uid="5"):
    text, rows = run(core.on_menu(adapter, uid, "m:video_mode"))
    if option == video_analysis.mode():
        assert not any(p.endswith(":" + option) for row in rows for _, p in row)
        assert video_analysis.MODES[option].lower() in text
        return text, rows
    action = next(p for row in rows for _, p in row if p.endswith(":" + option))
    text, rows = run(core.on_menu(adapter, uid, action))
    if option == "auto" and video_analysis.mode() != "auto":
        assert "платно" in text.lower() and "кажд" in text.lower()
        text, rows = run(core.on_menu(adapter, uid, button(rows, "m:video_mode_confirm:")))
    assert video_analysis.mode() == option
    return text, rows


def test_economy_while_uploading(mx, dual, mp4, llm, monkeypatch):
    # После смены режима удаляем загруженный файл без нового платного запроса.
    pick(mx, "auto")
    original = openai_direct._request

    async def change_mode(client, endpoint, **kwargs):
        result = await original(client, endpoint, **kwargs)
        if endpoint == "files":
            await core.on_menu(mx, "5", "m:video_mode_set:" +
                               video_analysis._revision(video_analysis._selection()[1]) + ":economy")
            assert video_analysis.mode() == "economy"
        return result

    monkeypatch.setattr(openai_direct, "_request", change_mode)
    did = run(core.submit(mx, "9", "Тест", "Описание ролика", mp4, kind="video", source_key="during-upload"))
    assert did and video_analysis.mode() == "economy"
    assert "Проверили насос." not in llm.calls[-1]["text"]
    assert [r.url.path for r in dual] == ["/v1/files", "/v1/files/file-test"]


@pytest.mark.parametrize("broken", ["oversize", 404, 503, "timeout", 401, 429])
def test_video_rendition_fallback_respects_authorization_and_rate_limits(adapter, monkeypatch, broken):
    async def details(*args, **kw):
        return {"urls": {"mp4_1080": "https://example.test/high", "mp4_720": "https://example.test/low"}}

    requested = []
    original = httpx.AsyncClient

    def respond(req):
        requested.append(req.url.path)
        if req.url.path == "/low":
            return httpx.Response(200, content=b"clip")
        if broken == "oversize":
            return httpx.Response(200, content=b"x" * 25)
        if broken == "timeout":
            raise httpx.ReadTimeout("timeout", request=req)
        return httpx.Response(broken)

    monkeypatch.setattr(adapter, "call", details)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    download = adapter._download_inner({"payload": {"token": "clip"}}, 20, "video")
    if broken in (401, 429):
        with pytest.raises(httpx.HTTPStatusError):
            run(download)
        assert requested == ["/high"]
    else:
        assert run(download) == b"clip" and requested == ["/high", "/low"]


def test_first_draft_has_astra_summary_and_single_post_request(mx, mp4, dual):
    assert video_analysis.mode() == "manual"
    choose(mx, ASTRA, "high")
    pick(mx, "auto")
    assert not dual
    did = run(core.submit(mx, "9", "Мастер", "", mp4, kind="video", source_key="new"))
    assert [r.url.path for r in dual] == ["/v1/files", "/v1/responses", "/v1/files/file-test", "/v1/responses"]
    video, post = (json.loads(r.content) for r in (dual[1], dual[3]))
    assert video["model"] == ASTRA and video["tools"][0]["type"] == "video_read"
    assert post["reasoning"]["effort"] == "high" and "Проверили насос." in str(post["input"])
    draft = core.get(did)
    assert draft["attempts"] == 1 and "Проверили насос." in video_analysis.notes(draft)
    assert "Сводк" in str(video_analysis.card_rows(draft))
    assert run(core.submit(mx, "9", "Мастер", "", mp4, kind="video", source_key="new")) == did
    run(core.on_action(mx, "5", "video_analysis", did, 1))
    assert "video_run" not in str(mx.sent("menu")[-1])
    assert len(dual) == 4
    assert run(core.on_action(mx, "5", "len_short", did, 1))[0]
    assert len(dual) == 5 and "Проверили насос." in str(json.loads(dual[-1].content)["input"])


def test_economy_rejects_old_paid_buttons_and_skips_saved_notes(mx, mp4, dual, llm):
    did = run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video"))
    old = run_button(mx, did, 1)
    pick(mx, "economy")
    assert video_analysis.card_rows(core.get(did)) == []
    for action in (old, "video_analysis", "video_notes_1", "video_use"):
        assert "экономн" in run(core.on_action(mx, "5", action, did, 1))[1].lower()
    run(core.submit(mx, "9", "Мастер", "Ещё видео", mp4, kind="video"))
    pick(mx, "manual")
    assert "устарела" in run(core.on_action(mx, "5", old, did, 1))[1]
    assert not dual and len(llm.calls) == 2
    assert run(core.on_action(mx, "5", run_button(mx, did, 1), did, 1))[0]
    assert "Проверили насос." in llm.calls[-1]["text"]
    pick(mx, "economy")
    assert run(core.on_action(mx, "5", "len_short", did, 2))[0]
    assert "Сводки из видео" not in llm.calls[-1]["text"]


def test_album_keeps_position_and_does_not_repeat_video_on_queue_retry(mx, mp4, png, dual, llm, monkeypatch):
    calls = []

    async def summarize(path, model):
        assert Path(path).is_file() and model == ASTRA
        calls.append(path)
        return f"Результат {len(calls)}"

    monkeypatch.setattr(video_analysis, "_summarize", summarize)
    pick(mx, "auto")
    album = [{"type": kind, "data": data} for kind, data in (("image", png), ("video", mp4), ("video", mp4))]
    llm.reply = RuntimeError("Пост временно недоступен")
    with pytest.raises(RuntimeError):
        run(core.submit_album(mx, "9", "Автор", "Описание", album, source_key="album"))
    llm.reply = "Пост"
    did = run(core.submit_album(mx, "9", "Автор", "Описание", album, source_key="album"))
    assert len(calls) == 2 and len(llm.calls) == 2
    draft = core.get(did)
    assert video_analysis.notes(draft) == "Видео №2: Результат 1\nВидео №3: Результат 2"
    assert video_analysis.notes(draft) in llm.calls[-1]["text"] and draft["attempts"] == 1
    run(core.submit(mx, "9", "Автор", "Фото", png))
    assert len(calls) == 2 and "Сводки" not in llm.calls[-1]["text"]


@pytest.mark.parametrize("failure", [core.AmbiguousGeneration, core.PermanentGeneration, asyncio.CancelledError])
def test_uncertain_automatic_attempt_requires_manual_retry(mx, mp4, dual, llm, monkeypatch, failure):
    calls = []

    async def summarize(path, model):
        calls.append(model)
        if len(calls) == 1:
            raise failure("Сбой")
        return "Повторили вручную"

    monkeypatch.setattr(video_analysis, "_summarize", summarize)
    pick(mx, "auto")
    if failure is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video", source_key="interrupt"))
    did = run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video", source_key="interrupt"))
    assert calls == [ASTRA] and len(llm.calls) == 1 and not video_analysis.notes(core.get(did))
    assert "⚠" in str(video_analysis.card_rows(core.get(did)))
    retry = run_button(mx, did, 1)
    if failure != core.PermanentGeneration:
        assert "Проверьте расходы" in mx.sent("menu")[-1][2]
    assert run(core.on_action(mx, "5", retry, did, 1))[0]
    run(core.on_action(mx, "5", retry, did, 1))
    assert calls == [ASTRA, ASTRA] and "Повторили вручную" in llm.calls[-1]["text"]


def test_mode_confirm_cancel_and_permissions(runtime, dual):
    root, _ = runtime
    child = spaces.get(create(root)["id"])
    _, rows = run(core.on_menu(root, "1", "m:video_mode"))
    auto = next(p for row in rows for _, p in row if p.endswith(":auto"))
    _, rows = run(core.on_menu(root, "1", auto))
    confirm = button(rows, "m:video_mode_confirm:")
    run(core.on_menu(root, "1", "m:video_mode"))
    run(core.on_menu(root, "1", confirm))
    assert video_analysis.mode() == "manual"
    _, rows = run(core.on_menu(root, "1", auto))
    confirm = button(rows, "m:video_mode_confirm:")
    with spaces.enter(child):
        for payload in ("m:video_mode", auto, confirm):
            assert "главный администратор" in run(core.on_menu(core.ADAPTERS["max"], "11", payload))[0]
        assert video_analysis.mode() == "manual"
    run(core.on_menu(root, "1", confirm))
    with spaces.enter(child):
        assert video_analysis.mode() == "auto"
    _, rows = run(core.on_menu(root, "1", "m:video_model"))
    gemini = next(p for row in rows for label, p in row if "Gemini 3.1" in label)
    run(core.on_menu(root, "1", gemini))
    run(core.on_menu(root, "1", confirm))
    assert video_analysis.mode() == "manual" and not dual


def test_global_modes_live_max_navigation(runtime, dual, monkeypatch):
    ad, _ = runtime
    seed_service_only()
    api = Api()
    monkeypatch.setattr(max_.Max, "send_menu", MAX_SEND_MENU)
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()

    async def scenario():
        await ad.http.aclose()
        ad.http = CLIENT(base_url=max_.API, transport=httpx.MockTransport(api.handler))

        async def click(label):
            payload = "w:0:m:service"
            if api.n:
                payload = next(b["payload"] for b in buttons(api.messages["m1"]) if label in b["text"])
            assert payload.startswith("w:0:") and len(payload) <= 1024
            await ad.handle({"update_type": "message_callback", "callback": {
                "callback_id": f"click-{len(api.calls)}", "user": {"user_id": 1}, "payload": payload},
                "message": {"body": {"mid": "m1"}} if api.n else None})
            assert api.n == 1 and not dual

        for label in ("", "Разбор видео", "Автоматический", "Отмена", "Автоматический", "Включить"):
            await click(label)
        assert video_analysis.mode() == "auto"
        await click("Экономный")
        assert video_analysis.mode() == "economy"
        await click("Ручной")
        assert video_analysis.mode() == "manual"
        await click("Сменить модель")
        assert "Astra" in api.messages["m1"]["text"] and "Astra" not in str(buttons(api.messages["m1"]))
        await click("Разбор видео")
        await click("Обслуживание")

    run(scenario())


@pytest.mark.parametrize("next_mode", ["auto", "manual", "economy"])
def test_captionless_video_through_max_queue_and_retry(adapter, dual, mp4, llm, monkeypatch, next_mode):
    async def download(att, limit, kind):
        adapter.downloads.append(kind)
        return mp4

    monkeypatch.setattr(adapter, "_download", download)
    incoming = event()
    body = incoming["message"]["body"]
    body.pop("text")
    body["attachments"] = [{"type": "video"}]
    run(adapter.on_message(incoming["message"]))
    assert adapter.notices[-1][1] == core.CAPTION_ASK
    pick(adapter, "auto")
    photo = event("photo")["message"]
    photo["body"]["text"] = ""
    run(adapter.on_message(photo))
    assert adapter.notices[-1][1] == core.CAPTION_ASK and not adapter.downloads
    worker = max_queue.Worker(adapter)
    key = max_queue.enqueue(incoming)
    start = time.time()
    llm.reply = RuntimeError("Сбой текста")
    assert run(worker.process_once(start)) and inbox(key)["state"] == "pending"
    assert len(dual) == 3 and not adapter.approvals
    if next_mode != "auto":
        pick(adapter, next_mode)
    llm.reply = "Пост"
    assert run(worker.process_once(start + 31)) and inbox(key)["state"] == "done"
    assert len(dual) == 3 and len(adapter.approvals) == 1 and adapter.downloads == ["video"]
    assert not max_queue.cache_dir(key).exists()
    assert len(llm.calls) == 2
    assert ("Проверили насос." in llm.calls[-1]["text"]) == (next_mode != "economy")
    assert "Проверили насос." in core.get(adapter.approvals[0])["video_analysis"]
    max_queue.enqueue(incoming)
    assert not run(worker.process_once(start + 65))


@pytest.mark.parametrize("initial", ["auto", "manual"])
def test_retry_after_download_failure_keeps_admission_without_new_video_charge(adapter, dual, mp4, llm, monkeypatch, initial):
    async def download(att, limit, kind):
        adapter.downloads.append(kind)
        if len(adapter.downloads) == 1:
            raise OSError("Скачивание прервалось")
        return mp4

    monkeypatch.setattr(adapter, "_download", download)
    incoming = event()
    body = incoming["message"]["body"]
    body["attachments"] = [{"type": "video"}]
    if initial == "auto":
        pick(adapter, "auto")
        body.pop("text")
    worker = max_queue.Worker(adapter)
    key = max_queue.enqueue(incoming)
    start = time.time()
    assert run(worker.process_once(start)) and inbox(key)["state"] == "pending"
    pick(adapter, "manual" if initial == "auto" else "auto")
    assert run(worker.process_once(start + 31)) and inbox(key)["state"] == "done"
    assert len(adapter.approvals) == 1 and not dual and len(llm.calls) == 1
    assert not max_queue.cache_dir(key).exists()


def test_switch_from_unavailable_gemini_to_only_remaining_astra(mx, dual, monkeypatch):
    _, rows = run(core.on_menu(mx, "5", "m:video_model"))
    gemini = next(p for row in rows for label, p in row if "Gemini 3.1" in label)
    run(core.on_menu(mx, "5", gemini))
    pick(mx, "auto")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    text, rows = run(core.on_menu(mx, "5", "m:video_mode"))
    assert "m:video_model" in {p for row in rows for _, p in row}
    assert "недоступна" in text and video_analysis.mode() == "manual"
    _, rows = run(core.on_menu(mx, "5", "m:video_model"))
    astra = next(p for row in rows for label, p in row if "Astra" in label)
    run(core.on_menu(mx, "5", astra))
    text, rows = run(core.on_menu(mx, "5", "m:video_mode"))
    assert "Astra" in text and "недоступна" not in text
    assert "m:video_model" not in {p for row in rows for _, p in row}
    assert video_analysis.mode() == "manual" and not dual


def test_removing_key_or_disabling_vision_stops_auto(mx, dual, mp4, llm, monkeypatch):
    pick(mx, "auto")
    monkeypatch.setenv("LLM_VISION", "0")
    assert video_analysis.mode() == "manual" and not video_analysis.available()
    assert "LLM_VISION" in run(core.on_menu(mx, "5", "m:video_mode"))[0]
    run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video"))
    monkeypatch.setenv("LLM_VISION", "1")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert video_analysis.mode() == "manual"
    run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video"))
    assert len(llm.calls) == 2 and not dual
    pick(mx, "auto")
    did = run(core.submit(mx, "9", "Мастер", "Описание", mp4, kind="video"))
    assert len(dual) == 1 and dual[0].url.host == "api.aitunnel.ru"
    assert json.loads(dual[0].content)["model"] == "gemini-2.5-flash-lite"
    assert "Через AITunnel" in video_analysis.notes(core.get(did)) and len(llm.calls) == 3


def test_max_card_back_summary_rewrite_and_duplicate_callback(mx, dual, mp4, llm, monkeypatch):
    pick(mx, "auto")
    api = Api()
    ad = max_.Max("token", "-1", ["5"], ["9"], admins=["5"])
    core.ADAPTERS["max"] = ad

    async def upload(path):
        return "video-token"

    monkeypatch.setattr(ad, "_upload_video", upload)

    async def scenario():
        await ad.http.aclose()
        ad.http = CLIENT(base_url=max_.API, transport=httpx.MockTransport(api.handler))

        async def press(mid, action):
            visible = buttons(api.messages[mid])
            payload = next((b["payload"] for b in visible if b["payload"].startswith(f"d:{action}:")), None)
            assert payload, (action, visible)
            callback = {"user": {"user_id": 5}, "callback_id": f"press-{len(api.calls)}", "payload": payload,
                        "message": {"body": {"mid": mid}}}
            await ad.on_callback(callback)
            return callback

        try:
            did = await core.submit(ad, "9", "Мастер", "Описание", mp4, kind="video")
            card = f"m{api.n}"
            for action in ("change", "length", "change", "back", "video_analysis"):
                await press(card, action)
            await press(f"m{api.n}", "video_notes_1")
            assert "Проверили насос." in api.messages[f"m{api.n}"]["text"]
            await press(f"m{api.n}", "video_analysis")
            await press(f"m{api.n}", "video_close")
            assert ad._ui("5")["menu"] is None
            await press(card, "video_analysis")
            await press(f"m{api.n}", "video_notes_1")
            again = await press(f"m{api.n}", "video_use")
            await ad.on_callback({**again, "callback_id": "repeat"})
            assert core.get(did)["attempts"] == 2 and len(llm.calls) == 2 and len(dual) == 3
            assert "Проверили насос." in llm.calls[-1]["text"]
        finally:
            await ad.http.aclose()

    run(scenario())


@pytest.mark.parametrize(("queue", "limit"), [("video_analysis", 1), ("llm", 3)])
def test_mode_switch_while_waiting_for_video_slot(mx, dual, mp4, llm, tmp_path, queue, limit):
    pick(mx, "auto")
    _, rows = run(core.on_menu(mx, "5", "m:video_mode"))
    economy = next(p for row in rows for _, p in row if p.endswith(":economy"))
    path = tmp_path / "queued.mp4"
    path.write_bytes(mp4)

    async def scenario():
        async with AsyncExitStack() as stack:
            for _ in range(limit):
                await stack.enter_async_context(resources.slot(queue, limit))
            task = asyncio.create_task(video_analysis.prepare([{"type": "video", "path": str(path)}], "waiting"))
            await asyncio.sleep(0)
            assert not task.done()
            await core.on_menu(mx, "5", economy)
        _, notes = await task
        assert not notes and not dual and not llm.calls

    run(scenario())


def test_failed_auto_clip_does_not_hide_other_summary(mx, mp4, dual, llm, monkeypatch):
    calls = []

    async def summarize(path, model):
        calls.append(model)
        if len(calls) == 1:
            raise core.BadImage("Не удалось прочитать")
        return "Сводка второго ролика"

    monkeypatch.setattr(video_analysis, "_summarize", summarize)
    pick(mx, "auto")
    album = [{"type": "video", "data": mp4}] * 2
    did = run(core.submit_album(mx, "9", "Мастер", "Описание", album))
    assert len(llm.calls) == 1 and calls == [ASTRA, ASTRA]
    assert video_analysis.notes(core.get(did)) == "Видео №2: Сводка второго ролика"
    run(core.on_action(mx, "5", "video_analysis", did, 1))
    _, _, text, rows = mx.sent("menu")[-1]
    assert "Не удалось" in text and "Проверьте расходы" not in text
    assert "video_run_1_" in str(rows) and "video_run_2_" not in str(rows)
    assert "video_notes_2" in str(rows)
