"""Регрессии приёма MAX, платных повторов и списков ошибок и правил."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import run
from test_durable_queue import adapter as adapter
from test_durable_queue import event, inbox
from test_openai_direct import dual as dual
from test_video_and_modes import mp4 as mp4
from test_video_modes import pick

import comparison
import core
import editor_rules
import max_
import max_actions
import max_queue
from services.menus import _rule_info


def test_poll_position_survives_restart_per_token(adapter, monkeypatch):
    calls = []

    async def poll(method, path, **kwargs):
        calls.append(kwargs["params"].get("marker"))
        if len(calls) > 3:
            raise asyncio.CancelledError
        return {"updates": [event(str(len(calls)))], "marker": 20 + len(calls)}

    monkeypatch.setattr(core, "SHUTTING_DOWN", True)  # один пакет за запуск
    monkeypatch.setattr(adapter, "call", poll)
    run(adapter.run())
    for token in ("other", "token"):
        restarted = max_.Max(token, "-1", [], [])
        monkeypatch.setattr(restarted, "call", poll)
        try:
            run(restarted.run())
        finally:
            run(restarted.http.aclose())
    assert calls == [None, None, 21]
    assert core.db.execute("SELECT count(*) FROM max_actions").fetchone()[0] == 3


def test_failed_poll_commit_replays_without_duplicate_material(adapter, monkeypatch):
    markers = []

    async def poll(method, path, **kwargs):
        markers.append(kwargs["params"].get("marker"))
        if len(markers) == 1:
            return {"marker": 10, "updates": []}
        if len(markers) == 2:
            core.db.execute("""CREATE TEMP TRIGGER reject_cursor BEFORE INSERT ON max_poll_cursor
                               BEGIN SELECT RAISE(ABORT, 'test write error'); END""")
        elif len(markers) == 3:
            core.db.execute("DROP TRIGGER reject_cursor")
            core.SHUTTING_DOWN = True
        else:
            raise asyncio.CancelledError
        return {"marker": 11, "updates": [event()]}

    monkeypatch.setattr(adapter, "call", poll)
    run(adapter.run())
    assert markers == [None, 10, 10]
    assert core.db.execute("SELECT marker FROM max_poll_cursor").fetchone()[0] == 11
    assert core.db.execute("SELECT count(*) FROM max_actions").fetchone()[0] == 1


@pytest.mark.parametrize("path", ["/messages", "/answers"])
def test_chat_wait_does_not_spend_global_slot_early(adapter, monkeypatch, path):
    clock = [0.0]
    sends = []

    async def advance(seconds):
        clock[0] += seconds + 0.00001

    async def request(method, path, **kw):
        sends.append(clock[0])
        return httpx.Response(200, json={}, request=httpx.Request(method, "https://example.test" + path))

    async def workload():
        for _ in range(3):
            await adapter.call("POST", path, params={"user_id": 1}, json={"text": "x"})
        for _ in range(30):
            await adapter.call("GET", "/me")

    monkeypatch.setattr(max_, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(asyncio, "sleep", advance)
    monkeypatch.setattr(adapter.http, "request", request)
    run(workload())
    assert len(sends) == 33 and sends[2] >= 1
    assert max(sum(t <= stamp < t + 1 for stamp in sends) for t in sends) <= 30


@pytest.mark.parametrize("initial", ["manual", "economy", "auto", "legacy"])
def test_auto_consent_frozen_before_handoff(adapter, dual, mp4, llm, monkeypatch, initial):
    async def download(*args):
        return mp4

    monkeypatch.setattr(adapter, "_download", download)
    incoming = event()
    incoming["message"]["body"]["attachments"] = [{"type": "video"}]
    if initial != "legacy":
        pick(adapter, initial)
    run(adapter._handle_limited(incoming))
    if initial == "legacy":
        row = core.db.execute("SELECT payload FROM max_actions").fetchone()
        data = json.loads(row[0])
        data.pop("_video_consent", None)
        core.db.execute("UPDATE max_actions SET payload=?", (json.dumps(data),))
        core.db.commit()
    if initial != "auto":
        pick(adapter, "auto")
    actions = max_actions.Worker(adapter)
    for state, claimed, operation in [("pending", "processing", actions.process),
                                      ("handoff", "handoff_processing", actions.process_handoff)]:
        row = core.db.execute("SELECT * FROM max_actions WHERE state=?", (state,)).fetchone()
        core.db.execute("UPDATE max_actions SET state=? WHERE id=?", (claimed, row["id"]))
        core.db.commit()
        run(operation(dict(row)))
    assert run(max_queue.Worker(adapter).process_once()) and len(adapter.approvals) == 1
    assert [r.url.path for r in dual] == (["/v1/files", "/v1/responses", "/v1/files/file-test"] if initial == "auto" else [])


@pytest.mark.parametrize("count,models", [(1, []), (1, ["gpt-5-mini"]), (2, ["gpt-6-luna", "gpt-5-mini"])])
def test_retry_after_draft_insert_restores_paid_options(adapter, llm, count, models):
    comparison._save_config({"enabled": bool(models), "models": models})
    key = max_queue.enqueue(event(count=count))
    now = inbox(key)["created"] + 1
    before = set(core.PHOTOS.glob("*"))
    core.db.execute("""CREATE TEMP TRIGGER reject_insert BEFORE INSERT ON drafts
                       BEGIN SELECT RAISE(ABORT, 'test write error'); END""")
    try:
        assert run(max_queue.Worker(adapter).process_once(now))
        assert inbox(key)["state"] == "pending" and not adapter.approvals
        assert set(core.PHOTOS.glob("*")) == before
    finally:
        core.db.execute("DROP TRIGGER reject_insert")
        core.db.commit()
    comparison._save_config({"enabled": False, "models": []})
    assert run(max_queue.Worker(adapter).process_once(now + 31))
    assert len(llm.calls) == max(len(models), 1)
    assert len(adapter.approvals) == 1 and inbox(key)["generation"] == ""
    draft = core.get(adapter.approvals[0])
    assert draft["post"] == llm.reply
    assert draft["selected_model"] == (models[0] if len(models) == 1 else "")
    assert [o["model"] for o in json.loads(draft["candidates"])] == (models if len(models) > 1 else [])


def test_paid_result_checkpoint_failure_does_not_resend(adapter, llm):
    key = max_queue.enqueue(event())
    now = inbox(key)["created"] + 1
    worker = max_queue.Worker(adapter)
    core.db.execute("""CREATE TEMP TRIGGER reject_result BEFORE UPDATE OF generation ON max_inbox
                       WHEN OLD.generation='sending'
                       BEGIN SELECT RAISE(ABORT, 'test write error'); END""")
    try:
        assert run(worker.process_once(now))
        assert inbox(key)["generation"] == "sending" and len(llm.calls) == 1
    finally:
        core.db.execute("DROP TRIGGER reject_result")
        core.db.commit()
    assert run(worker.process_once(now + 31))
    assert inbox(key)["state"] == "failed" and len(llm.calls) == 1 and not adapter.approvals


def test_interrupted_generation_requires_new_retry_button(adapter, llm):
    key = max_queue.enqueue(event())
    core.db.execute("UPDATE max_inbox SET state='processing',generation='sending' WHERE event_key=?", (key,))
    core.db.commit()
    max_queue.recover()
    worker = max_queue.Worker(adapter)
    assert run(worker.process_once()) and inbox(key)["state"] == "failed" and not llm.calls
    _, rows = run(core.on_menu(adapter, "5", "m:inbox"))
    first = rows[0][0][1]
    llm.reply = core.AmbiguousGeneration("unknown")
    run(core.on_menu(adapter, "5", first))
    assert run(worker.process_once()) and inbox(key)["state"] == "failed"
    _, rows = run(core.on_menu(adapter, "5", first))
    assert not run(worker.process_once()) and len(llm.calls) == 1
    fresh = rows[0][0][1]
    assert fresh != first
    llm.reply = "Готово"
    run(core.on_menu(adapter, "5", fresh))
    assert run(worker.process_once()) and inbox(key)["state"] == "done" and len(llm.calls) == 2


@pytest.mark.parametrize("status,content,expected", [
    (200, b'{"choices":[', "failed"),
    (200, b'{"choices":[{"message":{"content":""}}]}', "failed"),
    (200, json.dumps({"choices": [{"message": {"content": "x" * 4001}}]}).encode(), "failed"),
    (400, b'{}', "failed"),
    (429, b'{}', "pending"),
])
def test_provider_retry_policy(adapter, monkeypatch, status, content, expected):
    monkeypatch.setattr(core, "PROVIDER", "openai")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.aitunnel.ru/v1")
    monkeypatch.setenv("LLM_API_KEY", "mock")
    comparison._save_config({"enabled": status != 200, "models": ["gpt-6-luna", "gpt-5-mini"]})
    calls = []
    client = httpx.AsyncClient

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(status, content=content)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    key = max_queue.enqueue(event())
    worker = max_queue.Worker(adapter)
    now = inbox(key)["created"] + 1
    assert run(worker.process_once(now)) and inbox(key)["state"] == expected
    assert len(calls) == (1 if status == 200 else 2)
    assert run(worker.process_once(now + 31)) == (expected == "pending")


def test_failed_queue_stable_pages_and_retry_last_item(adapter):
    keys = sorted(max_queue.enqueue(event(str(i))) for i in range(6))
    core.db.execute("UPDATE max_inbox SET state='failed',created=100")
    core.db.commit()
    _, rows = run(core.on_menu(adapter, "5", "m:inbox"))
    assert [row[0][1] for row in rows[:-1]] == ["m:inretry:" + key for key in keys[:5]]
    _, last = run(core.on_menu(adapter, "5", rows[-1][0][1]))
    retry = last[0][0][1]
    assert keys[5] in retry and last[-1][0][1] == "m:inbox:0"
    _, after = run(core.on_menu(adapter, "5", retry))
    assert len(after) == 5 and inbox(keys[5])["state"] == "pending"
    assert all(inbox(key)["state"] == "failed" for key in keys[:5])


@pytest.mark.parametrize("common", [False, True])
def test_long_rules_and_buttons_share_complete_pages(common):
    rules = {i: f"Правило {i} " + "😀" * 480 for i in range(1, 8)}
    for value in rules.values():
        editor_rules.add(value, common=common)
    seen = set()
    prefix = "m:common_" if common else "m:"
    for page in range(3):
        text, rows = core.rules_view(page, common=common)
        assert len(text.encode("utf-16-le")) // 2 <= 4000
        buttons = [b for row in rows for b in row]
        visible = {i for i, value in rules.items() if value in text}
        assert visible and not visible & seen
        cards = [(int(t.split()[-1]), p) for t, p in buttons if p.startswith(prefix + "rule_info:")]
        assert {number for number, _ in cards} == visible
        for number, payload in cards:
            rule_text, actions = _rule_info(payload.split(":")[2:], common)
            rule_id = payload.split(":")[2]
            assert rules[number] in rule_text
            assert f"{prefix}del:{rule_id}:{page}:" in str(actions)
            assert f"{prefix}rule_set:{rule_id}:" in str(actions)
        assert any(p == f"{prefix}rules:{page + 1}" for t, p in buttons) == (page < 2)
        seen.update(visible)
    assert seen == set(rules)
