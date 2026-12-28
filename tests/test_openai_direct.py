"""Два раздельных ключа. Ни один тест не обращается к настоящим провайдерам."""
import json
from pathlib import Path

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons, make
from test_video_analysis import run_button
from test_video_and_modes import mp4 as mp4
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import comparison
import core
import ops
import spaces
from services import openai_direct, video_analysis

ASTRA = "gpt-6.3-astra"
LUNA = "gpt-6-luna"
SOL = "gpt-6.2-sol"
TUNNEL = "https://api.aitunnel.ru/v1"
CLIENT = httpx.AsyncClient


@pytest.fixture
def dual(monkeypatch, request):
    monkeypatch.setattr(core, "PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", TUNNEL)
    monkeypatch.setenv("LLM_API_KEY", "test-tunnel-only")
    monkeypatch.setenv("OPENAI_API_KEY", "test-direct-only")
    calls = []
    file_id = getattr(request, "param", "file-test")
    original = httpx.AsyncClient

    def handle(request):
        calls.append(request)
        if request.url.host == "api.aitunnel.ru":
            assert request.headers["authorization"] == "Bearer test-tunnel-only"
            return httpx.Response(200, json={"choices": [{"message": {"content": "Через AITunnel"}}]})
        assert request.url.host == "api.openai.com" and request.url.scheme == "https"
        assert request.headers["authorization"] == "Bearer test-direct-only"
        if request.method == "POST" and request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": file_id})
        if request.method == "DELETE" and request.url.path == f"/v1/files/{file_id}":
            return httpx.Response(200, json={"deleted": True})
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        output = [{"type": "reasoning"}]
        if "tools" in body:
            output += [{"type": "video_read_call", "status": "completed", "call_id": "v1"},
                       {"type": "video_read_call_output", "call_id": "v1", "status": "completed",
                        "execution": "server", "output": {"frames": [{"timestamp_seconds": 0}]}}]
        output.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Проверили насос."}]})
        return httpx.Response(200, json={"status": "completed", "output": output})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return calls


def button(rows, prefix):
    return next(action for row in rows for _, action in row if action.startswith(prefix))


def choose(mx, model, effort, uid="5"):
    text, rows = run(core.on_menu(mx, uid, "m:compare"))
    assert "OpenAI" in str(rows)
    model_button = button(rows, f"m:openai_model:{model}:")
    text, rows = run(core.on_menu(mx, uid, model_button))
    action = button(rows, f"m:openai_set:{model}:{effort}:")
    text, rows = run(core.on_menu(mx, uid, action))
    assert "OpenAI" in text and effort in text
    return action, rows


@pytest.mark.parametrize(("model", "effort"), [(LUNA, "none")] + [
    (model, effort) for model in (LUNA, SOL, ASTRA) for effort in ("low", "medium", "high", "xhigh", "max")
])
def test_explicit_post_model_and_effort_then_restore_tunnel(mx, dual, png, model, effort):
    saved = json.dumps({"enabled": True, "models": ["gemini-3.5-flash-lite"]})
    ops.set_setting("model_comparison", saved)
    assert comparison.default_model() == "gemini-3.5-flash-lite"
    _, rows = choose(mx, model, effort)
    assert not dual
    did = run(core.submit(mx, "9", "Мастер", "Проверили насос", png))
    assert core.get(did)["post"] == "Проверили насос."
    assert len(dual) == 1 and core.get(did)["candidates"] == "[]"
    body = json.loads(dual[0].content)
    assert body["model"] == model and body["reasoning"] == {"effort": effort}
    assert body["store"] is False and "tools" not in body
    assert "Проверили насос" in str(body["input"]) and body["instructions"].startswith(core.build_system())
    assert "Не выдумывай детали" in body["instructions"]
    image = next(part for part in body["input"][0]["content"] if part["type"] == "input_image")
    assert image["detail"] == "auto" and image["image_url"].startswith("data:image/jpeg;base64,")
    assert run(core.on_action(mx, "5", "len_short", did, 1))[0]
    assert json.loads(dual[-1].content)["model"] == model
    run(core.on_menu(mx, "5", button(rows, "m:openai_off:")))
    assert ops.get_setting("model_comparison") == saved
    assert run(core._openai("s", "t", None)) == "Через AITunnel"
    assert json.loads(dual[-1].content)["model"] == "gemini-3.5-flash-lite"


def test_invalid_effort_stale_buttons_and_global_permissions(runtime, dual):
    root, _ = runtime
    space = spaces.get(create(root)["id"])
    _, rows = run(core.on_menu(root, "1", "m:compare"))
    _, choices = run(core.on_menu(root, "1", button(rows, f"m:openai_model:{ASTRA}:")))
    high = button(choices, f"m:openai_set:{ASTRA}:high:")
    assert ":none:" not in str(choices)
    run(core.on_menu(root, "1", high.replace(":high:", ":none:")))
    assert comparison.default_model() == LUNA
    with spaces.enter(space):
        assert "главный администратор" in run(core.on_menu(core.ADAPTERS["max"], "11", high))[0]
    choose(root, SOL, "low", "1")
    assert "изменил" in run(core.on_menu(root, "1", high))[0]
    with spaces.enter(space):
        assert run(core._openai("a", "b", None)) == "Проверили насос."
    assert json.loads(dual[0].content)["model"] == SOL


def test_video_uploaded_for_astra_once_and_deleted_before_rewrite(mx, mp4, dual):
    choose(mx, LUNA, "none")
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    draft = core.get(did)
    assert len(dual) == 1
    assert "устарела" in run(core.on_action(mx, "5", "video_run_1_0_new", did, 1))[1]
    action = run_button(mx, did, 1)
    prompt = mx.sent("menu")[-1][2]
    assert "OpenAI" in prompt and "Astra" in prompt and "AITunnel" not in prompt
    assert run(core.on_action(mx, "5", action, did, 1))[0]
    assert [(r.method, r.url.path) for r in dual[1:]] == [
        ("POST", "/v1/files"), ("POST", "/v1/responses"), ("DELETE", "/v1/files/file-test"), ("POST", "/v1/responses")]
    upload = dual[1].content
    assert b"user_data" in upload and b"expires_after[seconds]" in upload and b"3600" in upload
    assert mp4 in upload and b"video/mp4" in upload
    assert Path(draft["video"]).is_file()
    body = json.loads(dual[2].content)
    assert body["model"] == ASTRA and body["store"] is False
    assert body["tools"] == [{"type": "video_read", "execution": "server"}]
    assert {"type": "input_video_reference", "execution": "server", "file_id": "file-test"} in body["input"][0]["content"]
    rewrite = json.loads(dual[-1].content)
    assert rewrite["model"] == LUNA and "Видео №1: Проверили насос." in str(rewrite)
    assert "устаревший" in run(core.on_action(mx, "5", action, did, 1))[1] and len(dual) == 5
    assert ASTRA in core.get(did)["video_analysis"]


@pytest.mark.parametrize("dual", ["file_AbC123", "file" + "a" * 60], indirect=True)
def test_openai_video_uses_hosted_file_ids_up_to_64_bytes(dual, tmp_path, mp4):
    path = tmp_path / "video.mp4"
    path.write_bytes(mp4)
    assert run(openai_direct.summarize_video(path, "Опиши видео")) == "Проверили насос."
    reference = json.loads(dual[1].content)["input"][0]["content"][0]
    assert reference["type"] == "input_video_reference" and reference["execution"] == "server"
    assert dual[-1].method == "DELETE" and dual[-1].url.path == "/v1/files/" + reference["file_id"]


@pytest.mark.parametrize("dual", ["file-" + "a" * 60, "unexpected"], indirect=True)
def test_invalid_openai_file_id_stops_before_paid_request(dual, tmp_path, mp4):
    path = tmp_path / "video.mp4"
    path.write_bytes(mp4)
    with pytest.raises(RuntimeError, match="идентификатор видео"):
        run(openai_direct.summarize_video(path, "Опиши видео"))
    assert len(dual) == 1 and dual[0].url.path == "/v1/files"


def test_video_can_still_use_gemini_with_separate_key(mx, dual, mp4, llm):
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    old = run_button(mx, did, 1)
    assert "AITunnel получит сводку" in mx.sent("menu")[-1][2]
    text, rows = run(core.on_menu(mx, "5", "m:video_model"))
    assert "Astra" in text and "Astra" not in str(rows)
    gemini = next(payload for row in rows for label, payload in row if "Gemini 3.1" in label)
    run(core.on_menu(mx, "5", gemini))
    assert "устарела" in run(core.on_action(mx, "5", old, did, 1))[1]
    assert run(core.on_action(mx, "5", run_button(mx, did, 1), did, 1))[0]
    assert len(dual) == 1 and json.loads(dual[0].content)["model"] == "gemini-3.1-flash-lite"


def test_key_is_redacted_and_not_interchangeable(dual, monkeypatch):
    assert "test-direct-only" not in core.redact("error test-direct-only")
    for bad in ("sk-aitunnel-test", "test-tunnel-only"):
        monkeypatch.setenv("OPENAI_API_KEY", bad)
        assert "OPENAI_API_KEY" in core.llm_config_problem()
    assert not dual


def test_switch_back_to_default_reroutes_general_regeneration(mx, dual, png):
    _, rows = choose(mx, ASTRA, "high")
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", png))
    run(core.on_menu(mx, "5", button(rows, "m:openai_off:")))
    assert run(core.on_action(mx, "5", "regen", did, 1))[0]
    assert core.get(did)["post"] == "Через AITunnel"
    assert core.get(did)["selected_model"] == ""
    assert dual[-1].url.host == "api.aitunnel.ru"


def test_tunnel_settings_retained_when_key_removed(mx, dual, monkeypatch):
    ops.set_setting("video_analysis_model", "[2,7]")
    assert video_analysis._selection() == (3, 0)
    action, _ = choose(mx, SOL, "medium")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert video_analysis._selection() == (2, 7)
    assert "openai_model" not in str(run(core.on_menu(mx, "5", "m:compare")))
    assert "изменил" in run(core.on_menu(mx, "5", action))[0]
    assert run(core._openai("s", "t", None)) == "Через AITunnel"
    assert len(dual) == 1


@pytest.mark.parametrize(("code", "expected"), [(401, core.PermanentGeneration), (429, RuntimeError),
                                                (408, core.AmbiguousGeneration), (500, core.AmbiguousGeneration),
                                                (307, core.AmbiguousGeneration), (200, core.IncompleteGeneration)])
def test_no_cross_provider_retry_or_error_leak(mx, dual, monkeypatch, code, expected):
    choose(mx, LUNA, "medium")
    calls = []

    def failure(request):
        calls.append(request)
        return httpx.Response(code, json={"error": "private test-direct-only", "status": "incomplete"},
                              headers={"Location": TUNNEL})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(failure), **kw))
    with pytest.raises(expected) as error:
        run(core.generate_options("", "Описание"))
    assert len(calls) == 1 and calls[0].url.host == "api.openai.com"
    assert "private" not in str(error.value) and "test-direct-only" not in str(error.value)
    assert comparison.MODEL.get() is None


def test_video_timeout_deletes_file_and_never_replays_button(mx, llm, mp4, dual, monkeypatch):
    did = run(core.submit(mx, "9", "Мастер", "Описание работы", mp4, kind="video"))
    action = run_button(mx, did, 1)
    calls = []

    def timeout(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-test"})
        if request.url.path == "/v1/responses":
            raise httpx.ReadTimeout("timeout", request=request)
        assert request.method == "DELETE"
        return httpx.Response(503)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(timeout), **kw))
    assert "Проверьте расходы" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert "устарела" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert calls == ["/v1/files", "/v1/responses", "/v1/files/file-test"]
    draft = core.get(did)
    assert draft["status"] == "pending" and draft["attempts"] == 1 and len(llm.calls) == 1
    assert json.loads(draft["video_analysis"])[draft["video"]]["state"] == "unknown"


def test_no_summary_without_video_read_or_from_only_commentary():
    answer = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Изучаю видео."}]}
    with pytest.raises(core.IncompleteGeneration, match="чтение ролика"):
        openai_direct._answer({"status": "completed", "output": [answer]}, video=True)
    with pytest.raises(core.IncompleteGeneration):
        openai_direct._answer({"status": "completed", "output": [dict(answer, phase="commentary")]}, video=False)


@pytest.mark.parametrize("status", ["in_progress", "incomplete"])
def test_unfinished_video_read_cannot_confirm_summary(status):
    items = [
        {"type": "video_read_call", "status": "completed", "call_id": "v1"},
        {"type": "video_read_call_output", "execution": "server", "status": status,
         "call_id": "v1", "output": {"frames": [{"timestamp_seconds": 0}]}},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Текст"}]},
    ]
    with pytest.raises(core.IncompleteGeneration, match="чтение ролика"):
        openai_direct._answer({"status": "completed", "output": items}, video=True)


def test_direct_settings_in_max_edit_one_menu_without_payment(monkeypatch, llm):
    monkeypatch.setenv("LLM_BASE_URL", TUNNEL)
    monkeypatch.setenv("OPENAI_API_KEY", "test-direct-only")

    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def press(payload):
            await adapter.on_callback({"callback_id": payload, "user": {"user_id": 1}, "payload": payload,
                                       "message": {"body": {"mid": "m1"}} if api.n else None})
            return {b["text"]: b["payload"] for b in buttons(api.messages["m1"])}

        try:
            menu = await press("m:compare")
            levels = await press(menu["OpenAI · GPT-6.3 Astra"])
            assert all("none" not in value for value in levels.values())
            menu = await press(levels["Средний · medium"])
            assert "✅ OpenAI · GPT-6.3 Astra" in menu
            assert comparison.default_model() == f"openai/{ASTRA}:medium"
            menu = await press(menu["↩ Вернуть AITunnel"])
            assert "☑ Выбрать модели" in menu and api.n == 1 and not llm.calls
        finally:
            await adapter.http.aclose()

    run(scenario())
