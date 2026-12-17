import base64
import io
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from conftest import run
from PIL import Image, ImageDraw
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import core
import max_
import max_actions
import max_queue
import spaces
from services.media import draft_attachments


def seed_draft(png):
    photo = core.save_photo(png)
    cur = core.db.execute("INSERT INTO drafts(platform,author_id,source_text,photo,post,created,footer) "
                          "VALUES('max','9','Описание',?,'Готовый текст',?,'{}')", (photo, time.time()))
    core.db.commit()
    return cur.lastrowid, photo


def callback(space, action, did, attempt, uid=1):
    return {"update_type": "message_callback",
            "callback": {"user": {"user_id": uid}, "callback_id": action, "payload": f"w:{space.id}:d:{action}:{did}:{attempt}"}}


def material(mid, count=1, uid=1):
    return {"update_type": "message_created", "message": {
        "sender": {"user_id": uid}, "recipient": {"chat_type": "dialog"},
        "body": {"mid": mid, "attachments": [{"type": "image"}] * count}}}


async def handoff(root, update):
    max_actions.enqueue({**update, "_route_on_process": True, "_material_to_inbox": True})
    key = core.db.execute("SELECT event_key FROM max_actions ORDER BY id DESC LIMIT 1").fetchone()[0]
    worker = max_actions.Worker(root)
    core.db.execute("UPDATE max_actions SET state='processing' WHERE event_key=?", (key,))
    core.db.commit()
    row = core.db.execute("SELECT * FROM max_actions WHERE event_key=?", (key,)).fetchone()
    await worker.process(row)
    row = core.db.execute("SELECT * FROM max_actions WHERE event_key=?", (key,)).fetchone()
    event = json.loads(row["payload"])
    assert row["state"] == "handoff"
    core.db.execute("UPDATE max_actions SET state='handoff_processing' WHERE event_key=?", (key,))
    core.db.commit()
    await worker.process_handoff(row)
    return event["message"]


def test_admin_edits_attachments_in_original_workspace_and_publishes_text_only(runtime, monkeypatch, png, llm):
    root, messages = runtime
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    workspace = spaces.get(create(root, telegram="-200")["id"])
    other = spaces.get(create(root, 1, -102)["id"])
    previews = AsyncMock()
    monkeypatch.setattr(max_.Max, "send_for_approval", previews)
    monkeypatch.setattr(max_.Max, "_download", AsyncMock(return_value=png))
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    monkeypatch.setattr(max_.Max, "publish", AsyncMock())
    telegram = workspace.memory["ADAPTERS"]["tg"].bot
    send_text, send_photo = AsyncMock(), AsyncMock()
    monkeypatch.setattr(telegram, "send_message", send_text)
    monkeypatch.setattr(telegram, "send_photo", send_photo)

    async def scenario():
        with spaces.enter(workspace):
            did, first = seed_draft(png)
        await root.handle(callback(workspace, "change", did, 1))
        assert ("📎 Вложения", f"d:media_open:{did}:1") in [button for row in messages[-1][2] for button in row]
        await root.handle(callback(workspace, "media_open", did, 1))
        assert ("Заменить №1", f"d:media_replace_1:{did}:1") in [button for row in messages[-1][2] for button in row]
        await root.handle(callback(workspace, "media_add", did, 1))
        event = await handoff(root, material("add-photo", count=2))
        assert event["_space"] == workspace.id and event["_media_edit"]["did"] == did
        worker = max_queue.Worker(root)
        assert await worker.process_once()
        with spaces.enter(workspace):
            d = core.get(did)
            assert d["attempts"] == 2 and d["post"] == "Готовый текст"
            original = [item["path"] for item in core.draft_media(d)]
            assert len(original) == 3 and original[0] == first
            assert core.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 1
        assert other.db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
        await root.handle(callback(workspace, "media_replace_2", did, 2))
        await handoff(root, material("replace-photo"))
        assert await worker.process_once()
        with spaces.enter(workspace):
            d = core.get(did)
            after = [item["path"] for item in core.draft_media(d)]
            assert d["attempts"] == 3 and after[::2] == original[::2] and after[1] != original[1]
            assert not Path(original[1]).exists()
        await root.handle(callback(workspace, "media_remove_1", did, 2))  # old keyboard
        assert workspace.db.execute("SELECT attempts FROM drafts").fetchone()[0] == 3
        for attempt in (3, 4, 5):
            await root.handle(callback(workspace, "media_remove_1", did, attempt))
        with spaces.enter(workspace):
            d = core.get(did)
            assert d["attempts"] == 6 and not draft_attachments(d) and d["post"] == "Готовый текст"
            assert all(not Path(path).exists() for path in after)
            adapter = core.ADAPTERS["max"]
            ok, _ = await core.on_action(adapter, "1", "okyes", did, 6)
            assert ok and core.get(did)["status"] == "published"
        send_text.assert_awaited_once_with(-200, "Готовый текст")
        send_photo.assert_not_awaited()
        assert previews.await_count == 5 and not llm.calls

    run(scenario())


def test_media_panel_preserves_last_candidate_and_rejects_invalid_slots(mx, png):
    did, photo = seed_draft(png)
    core._set(did, candidates=json.dumps([{"post": "Первый"}, {"post": "Второй"}, {"post": "Третий"}]))
    before = core.get(did)

    def click(action):
        return run(core.on_action(mx, "5", action, did, before["attempts"]))

    assert click("media_open_2_turn_1") == (False, "")
    assert mx.sent("menu")[-1][3][-1][0][1] == f"d:media_open_2:{did}:1"
    assert click("media_open_2") == (False, "")
    assert mx.sent("menu")[-1][3][-1][0][1] == f"d:media_back_2:{did}:1"
    assert click("media_back_2") == (False, "")
    _, _, post, rows = mx.sent("menu")[-1]
    assert post == "Третий" and rows[0][0][1] == f"d:choose_2:{did}:1"
    for action in ("media_open_3", "media_back_3", "media_open_2_turn_0", "media_replace_2",
                   "media_remove_0", "media_remove_١", "media_left_99"):
        ok, error = click(action)
        assert not ok and error
    assert len(mx.sent("menu")) == 3 and ("max", "5") not in core.WAITING_MEDIA
    assert core.get(did) == before and Path(photo).exists()


@pytest.mark.parametrize("direction,size,corner", [("left", (30, 40), (4, 35)), ("right", (30, 40), (25, 4)),
                                                    ("half", (40, 30), (35, 25))])
def test_turn_photo_replaces_only_selected_attachment_and_updates_generation_preview(mx, llm, png, direction, size, corner):
    buf = io.BytesIO()
    with Image.new("RGB", (40, 30), "white") as photo:
        ImageDraw.Draw(photo).rectangle((0, 0, 12, 12), fill="red")
        photo.save(buf, "PNG")
    did = run(core.submit_album(mx, "9", "Анна", "Проверили форсунку",
                               [{"type": "image", "data": data} for data in (png, buf.getvalue())]))
    before = core.get(did)
    previous = core.draft_media(before)
    action = f"media_{direction}_2"
    assert "нет прав" in run(core.on_action(mx, "9", action, did, 1))[1]
    assert run(core.on_action(mx, "5", action, did, 1)) == (True, "")
    after = core.get(did)
    rotated = core.draft_media(after)
    with Image.open(rotated[1]["path"]) as image:
        red, green, blue = image.getpixel(corner)
        assert image.size == size and red > 200 and green < 50 and blue < 50
    assert rotated[0] == previous[0] and after["post"] == before["post"]
    assert after["attempts"] == 2 and not Path(previous[1]["path"]).exists()
    assert len(llm.calls) == 1
    assert "устаревший" in run(core.on_action(mx, "5", action, did, 1))[1]
    assert run(core.on_action(mx, "5", "regen", did, 2))[0]
    assert base64.b64decode(llm.calls[-1]["b64"]) == Path(after["photo"]).read_bytes()


@pytest.mark.parametrize("change", ["cancel", "partial", "revoke", "another_draft"])
def test_queued_media_edit_never_changes_other_draft_or_creates_submission(runtime, monkeypatch, png, change):
    root, _ = runtime
    space = spaces.get(create(root)["id"])
    other = spaces.get(create(root, 22, -102)["id"]) if change == "another_draft" else None
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    monkeypatch.setattr(max_.Max, "send_for_approval", AsyncMock())
    download = AsyncMock(return_value=png)
    monkeypatch.setattr(max_.Max, "_download", download)

    async def scenario():
        with spaces.enter(space):
            did, photo = seed_draft(png)
        await root.handle(callback(space, "media_replace_1", did, 1))
        await handoff(root, material("obsolete-photo"))
        if other is not None:
            with spaces.enter(other):
                other_did, _ = seed_draft(png)
            await root.handle(callback(other, "show", other_did, 1))
        with spaces.enter(space):
            adapter = core.ADAPTERS["max"]
            if change == "cancel":
                assert await core.on_text(adapter, "1", "/cancel")
            elif change == "partial":
                core._set(did, published_to="max")
            elif change == "revoke":
                adapter.admins.remove("1")
        assert await max_queue.Worker(root).process_once()
        download.assert_not_awaited()
        assert [tuple(row) for row in space.db.execute("SELECT attempts,photo FROM drafts")] == [(1, photo)]
        assert Path(photo).exists()

    run(scenario())


def test_media_delta_keeps_draft_and_retries_preview_when_max_is_unavailable(runtime, monkeypatch, png):
    root, _ = runtime
    space = spaces.get(create(root)["id"])
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    preview = AsyncMock(side_effect=[RuntimeError("offline"), None])
    monkeypatch.setattr(max_.Max, "send_for_approval", preview)
    with spaces.enter(space):
        did, photo = seed_draft(png)
    run(root.handle(callback(space, "media_remove_1", did, 1)))
    with spaces.enter(space):
        assert not Path(photo).exists() and not core.get(did)["photo"]
        assert len(core.db.execute("SELECT * FROM deferred").fetchall()) == 1
        assert run(core.ops.flush_deferred(did=did)) == 1
        assert len(core.db.execute("SELECT * FROM deferred").fetchall()) == 0
