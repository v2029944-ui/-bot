import base64
import json
import subprocess
from pathlib import Path

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons, make
from test_video_and_modes import mp4 as mp4
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import core
import spaces
from services import generation, video_analysis


@pytest.fixture
def aitunnel(monkeypatch):
    monkeypatch.setattr(core, "PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.aitunnel.ru/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")


def controls(rows):
    return {payload for row in rows for _, payload in row}


def run_button(mx, did, attempt, number=1):
    run(core.on_action(mx, "5", "video_analysis", did, attempt))
    prefix = f"d:video_run_{number}_"
    return next(payload.split(":")[1] for payload in controls(mx.sent("menu")[-1][3]) if payload.startswith(prefix))


def test_global_video_model_picker_updates_all_spaces(runtime, aitunnel):
    root, _ = runtime
    workspace = spaces.get(create(root)["id"])
    _, rows = run(core.on_menu(root, "1", "m:service"))
    assert "m:video_mode" in controls(rows) and "m:video_model" not in controls(rows)
    _, rows = run(core.on_menu(root, "1", "m:video_mode"))
    assert "m:video_model" in controls(rows)
    current, rows = run(core.on_menu(root, "1", "m:video_model"))
    assert "Gemini 2.5" in current
    assert controls(rows) == {f"m:video_model_set:0:{index}" for index in (1, 2)} | {"m:video_mode"}
    text, rows = run(core.on_menu(root, "1", "m:video_model_set:0:2"))
    assert "Выбрана Gemini 3.5 Flash-Lite" in text
    assert "m:video_model_set:1:1" in controls(rows)
    assert "уже изменился" in run(core.on_menu(root, "1", "m:video_model_set:0:1"))[0]
    with spaces.enter(workspace):
        adapter = core.ADAPTERS["max"]
        assert "главный администратор" in run(core.on_menu(adapter, "11", "m:video_model_set:1:0"))[0]
        assert video_analysis._selection() == (2, 1)


@pytest.mark.parametrize("index", range(3))
def test_video_uses_selected_model_sends_mp4_and_regenerates_from_saved_summary(mx, llm, mp4, aitunnel, monkeypatch, index):
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    if index:
        run(core.on_menu(mx, "5", f"m:video_model_set:0:{index}"))
    action = run_button(mx, did, 1)
    assert len(llm.calls) == 1
    assert "нет прав" in run(core.on_action(mx, "9", action, did, 1))[1]
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": "Мастер говорит, что проверили форсунку."}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(generation.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    assert run(core.on_action(mx, "5", action, did, 1)) == (True, "")
    assert len(calls) == 1 and calls[0]["model"] == video_analysis.MODELS[index]
    data_url = calls[0]["messages"][0]["content"][1]["video_url"]["url"]
    draft = core.get(did)
    assert data_url.startswith("data:video/mp4;base64,")
    assert base64.b64decode(data_url.split(",")[1]) == Path(draft["video"]).read_bytes()
    assert draft["attempts"] == 2 and "говорит, что проверили форсунку" in llm.calls[-1]["text"]
    assert "вспомогательные данные" in llm.calls[-1]["system"]
    assert "устаревший" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert run(core.on_action(mx, "5", "len_short", did, 2))[0]
    assert len(calls) == 1 and "говорит, что проверили форсунку" in llm.calls[-1]["text"]
    run(core.on_action(mx, "5", "video_notes_1", did, 3))
    assert video_analysis.MODELS[index] in mx.sent("menu")[-1][2]


def test_ambiguous_video_request_requires_new_button_and_cannot_replay(mx, llm, mp4, aitunnel, monkeypatch):
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    action = run_button(mx, did, 1)
    calls = []

    async def interrupted(path, model):
        calls.append(model)
        raise core.AmbiguousGeneration("timeout")

    monkeypatch.setattr(video_analysis, "_summarize", interrupted)
    assert "Проверьте расходы" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert "устарела" in run(core.on_action(mx, "5", action, did, 1))[1]
    retry = run_button(mx, did, 1)
    assert "Проверьте расходы" in mx.sent("menu")[-1][2]
    assert retry != action and len(calls) == 1 and len(llm.calls) == 1
    run(core.on_menu(mx, "5", "m:video_model_set:0:1"))
    assert "устарела" in run(core.on_action(mx, "5", retry, did, 1))[1]
    assert len(calls) == 1


def test_saved_summary_survives_failed_post_generation(mx, llm, mp4, aitunnel, monkeypatch):
    requests = []

    async def summary(path, model):
        requests.append(model)
        return "Мастер говорит, что проверили насос."

    monkeypatch.setattr(video_analysis, "_summarize", summary)
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    action = run_button(mx, did, 1)
    llm.reply = RuntimeError("Генерация временно недоступна")
    assert "Сводка сохранена" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert "устарела" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert core.get(did)["status"] == "pending" and core.get(did)["attempts"] == 1
    llm.reply = "Проверили насос."
    assert run(core.on_action(mx, "5", "video_use", did, 1))[0]
    assert len(requests) == 1 and "говорит, что проверили насос" in llm.calls[-1]["text"]


def test_album_keeps_summaries_for_unchanged_videos_and_discards_turned_video(mx, llm, mp4, png, aitunnel, monkeypatch):
    async def summary(path, model):
        return "Видно, как проверяют деталь."

    monkeypatch.setattr(video_analysis, "_summarize", summary)
    album = [{"type": kind, "data": data} for kind, data in (("image", png), ("video", mp4), ("video", mp4))]
    did = run(core.submit_album(mx, "9", "Мастер", "Описание работы", album))
    run(core.on_action(mx, "5", run_button(mx, did, 1, 2), did, 1))
    run(core.on_action(mx, "5", run_button(mx, did, 2, 3), did, 2))
    assert set(json.loads(core.get(did)["video_analysis"])) == {item["path"] for item in core.draft_media(core.get(did))[1:]}
    assert run(core.on_action(mx, "5", "media_half_2", did, 3))[0]
    after = core.get(did)
    assert set(json.loads(after["video_analysis"])) == {core.draft_media(after)[2]["path"]}
    assert "Видео №2" not in video_analysis.notes(after)
    core._set(did, published_to="max")
    assert "Публикация уже началась" in run(core.on_action(mx, "5", "video_analysis", did, 4))[1]
    core._set(did, published_to="")
    assert run(core.on_action(mx, "5", "delyes", did, 4))[0]
    assert core.get(did)["video_analysis"] == "{}"


def test_max_video_button_starts_with_a_paid_choice(aitunnel, llm, mp4, monkeypatch):
    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "video-token"

        monkeypatch.setattr(adapter, "_upload_video", upload)
        try:
            did = await core.submit(adapter, "9", "Мастер", "Проверили форсунку", mp4, kind="video")
            card = f"m{api.n}"
            payload = next(b["payload"] for b in buttons(api.messages[card]) if b["text"] == "🎬 Разобрать видео")
            await adapter.on_callback({"callback_id": "video", "user": {"user_id": 1}, "payload": payload,
                                       "message": {"body": {"mid": card}}})
            menu = api.of("POST")[-1][3]
            assert [(b["text"], b["payload"]) for b in buttons(menu) if "платно" in b["text"]] == [
                ("Разобрать №1 (платно)", f"d:video_run_1_0_new:{did}:1")
            ]
            assert len(llm.calls) == 1 and card in api.messages
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_oversize_video_is_compressed_for_analysis_without_losing_audio(mp4, monkeypatch, tmp_path):
    source, audio = tmp_path / "video.mp4", tmp_path / "video-audio.mp4"
    source.write_bytes(mp4)
    subprocess.run([core._ffmpeg(), "-nostdin", "-loglevel", "error", "-i", str(source),
                    "-f", "lavfi", "-i", "sine=frequency=440", "-shortest", "-c:v", "copy",
                    "-c:a", "aac", str(audio)], check=True)
    original = audio.read_bytes()
    padding = 256 * 1024
    audio.write_bytes(original + (padding + 8).to_bytes(4, "big") + b"free" + bytes(padding))
    monkeypatch.setattr(video_analysis, "ANALYSIS_BYTES", 128 * 1024)
    remuxed = tmp_path / "analysis.mp4"
    remuxed.write_bytes(base64.b64decode(video_analysis._inline_video(audio)))
    info = subprocess.run([core._ffmpeg(), "-hide_banner", "-i", str(remuxed)], capture_output=True, text=True)
    assert remuxed.stat().st_size <= video_analysis.ANALYSIS_BYTES
    assert "Video: h264" in info.stderr and "Audio: aac" in info.stderr
    assert abs(core._probe(audio)[0] - core._probe(remuxed)[0]) < 0.25
