import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons, make

import core
import max_
from services import review_media


class ReviewApi(Api):
    def __init__(self):
        super().__init__()
        self.recipients = {}
        self.delete_statuses = {}

    async def handler(self, request):
        response = await super().handler(request)
        if request.method == "POST" and request.url.path == "/messages":
            uid = request.url.params.get("user_id")
            self.recipients[f"m{self.n}"] = {"chat_type": "dialog", "user_id": int(uid)} if uid else {"chat_type": "channel"}
        elif request.method == "GET" and response.status_code == 200:
            mid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"recipient": self.recipients[mid], "body": {"mid": mid, **self.messages[mid]}})
        elif request.method == "DELETE" and request.url.path == "/messages":
            mid = request.url.params["message_id"]
            status = self.delete_statuses.pop(mid, 200)
            if status in (200, 404):
                self.messages.pop(mid, None)
            return httpx.Response(status, json={})
        return response

    def mids(self, method):
        return [entry[2]["message_id"] for entry in self.of(method)]


def add_draft(did, status="pending", attempt=1, candidates=None):
    core.db.execute("INSERT INTO drafts (id,status,attempts,post,candidates) VALUES (?,?,?,'Черновик',?)",
                    (did, status, attempt, json.dumps(candidates or [])))
    core.db.commit()


def test_changed_draft_stops_delivery_before_send(monkeypatch):
    async def scenario():
        api = Api()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        add_draft(93)

        async def change_before_send(*args, preflight, **kwargs):
            assert preflight()["attempts"] == 1
            core._set(93, attempts=2)
            preflight()

        monkeypatch.setattr(adapter, "_send", change_before_send)
        try:
            with pytest.raises(RuntimeError, match="Версия черновика изменилась"):
                await adapter.send_for_approval("1", 93, None, "Черновик")
        finally:
            await adapter.http.aclose()

    run(scenario())


def track(mid, did, attempt=1, uid=None):
    core.db.execute("INSERT INTO max_draft_ui VALUES (?,?,?)", (mid, did, attempt))
    if uid is not None:
        core.db.execute("INSERT INTO max_draft_recipient VALUES (?,?)", (mid, uid))
    core.db.commit()


@pytest.mark.parametrize("published_to", ["", "max"])
def test_close_hides_only_this_admins_card_and_preserves_draft_across_recovery(png, monkeypatch, published_to):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        adapter.admins.append("2")
        photo = core.save_photo(png)

        async def upload(path):
            return "photo-token"

        monkeypatch.setattr(adapter, "_upload_image", upload)
        try:
            add_draft(101)
            core._set(101, photo=photo, created=time.time(), published_to=published_to,
                      video_analysis='{"test-video":{"summary":"Сводка"}}')
            before = core.get(101)
            await adapter.send_for_approval("1", 101, photo, before["post"], resume=True)
            await adapter.send_for_approval("2", 101, photo, before["post"], resume=True)
            before = core.get(101)
            payload = next(b["payload"] for b in buttons(api.messages["m1"]) if b["text"] == "Закрыть")

            async def close(uid, event):
                await adapter.on_callback({"callback_id": event, "user": {"user_id": uid}, "payload": payload,
                                           "message": {"body": {"mid": "m1"}}})

            await close(2, "not-my-card")
            assert not api.mids("DELETE")
            await close(1, "hide")
            assert api.mids("DELETE") == ["m1"] and set(api.messages) == {"m2"}
            assert core.get(101) == before and Path(photo).is_file()
            text, rows = core.pending_view(adapter, uid="1")
            assert "Черновик" in text and any(p == "d:show:101:1" for row in rows for _, p in row)

            core.startup()
            assert core.db.execute("SELECT 1 FROM deferred WHERE did=101").fetchone() is None
            await adapter.send_for_approval("1", 101, photo, before["post"], resume=True)
            assert len(api.of("POST")) == 2
            await core.on_action(adapter, "1", "show", 101, 1)
            assert set(api.messages) == {"m2", "m3"} and core.get(101) == before
            await close(1, "old-button")
            assert set(api.messages) == {"m2", "m3"}
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_close_hides_all_comparison_cards_and_clears_refused_message():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        try:
            add_draft(101, candidates=[{"model": "A", "post": "Вариант А"}, {"model": "B", "post": "Вариант Б"}])
            before = core.get(101)
            await adapter.send_for_approval("1", 101, None, before["post"], resume=True)
            before = core.get(101)
            api.delete_statuses["m1"] = 403
            payload = next(b["payload"] for b in buttons(api.messages["m1"]) if b["text"] == "Закрыть")
            await adapter.on_callback({"callback_id": "hide", "user": {"user_id": 1}, "payload": payload,
                                       "message": {"body": {"mid": "m1"}}})
            assert set(api.mids("DELETE")) == {"m1", "m2"}
            assert api.messages == {"m1": {"text": "Карточка закрыта. Пост доступен в «На проверке».", "attachments": []}}
            assert core.get(101) == before
            core.startup()
            assert core.db.execute("SELECT 1 FROM deferred WHERE did=101").fetchone() is None
            await core.on_action(adapter, "1", "show", 101, 1)
            assert {api.messages[mid]["text"] for mid in ("m3", "m4")} == {"Вариант А", "Вариант Б"}
        finally:
            await adapter.http.aclose()

    run(scenario())


@pytest.mark.parametrize("action", ["media_right_1", "media_remove_1", "media_replace_1", "media_add",
                                    "regen", "len_short", "manual", "show"])
def test_replacement_retires_the_previous_card_before_returning(action, png, llm, monkeypatch):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter

        async def upload(path):
            return "photo-token"

        async def download(*args):
            return png

        monkeypatch.setattr(adapter, "_upload_image", upload)
        monkeypatch.setattr(review_media.max_queue, "download", download)
        try:
            did = await core.submit(adapter, "9", "Мастер", "Описание работы", png)
            first = f"m{api.n}"
            if action == "manual":
                await core._apply_edit(adapter, "1", did, 1, "Проверили форсунку.")
            else:
                await core.on_action(adapter, "1", action, did, 1)
                if action in ("media_replace_1", "media_add"):
                    waiting = core.WAITING_MEDIA[("max", "1")]
                    await review_media.receive(adapter, "1", waiting, [{"type": "image"}], "new-source")
            assert first not in api.messages and api.mids("DELETE") == [first]
            latest = core.get(did)
            active = [row[0] for row in core.db.execute(
                "SELECT mid FROM max_approval_delivery WHERE did=? AND uid='1' AND attempt=?", (did, latest["attempts"]))]
            assert len(active) == 1 and active[0] in api.messages

            # A deferred retry reuses the replacement, including the one from a manual reopening.
            posts = len(api.of("POST"))
            await adapter.send_for_approval("1", did, latest["photo"], latest["post"], resume=True, **core.media_kw(latest))
            assert len(api.of("POST")) == posts and api.mids("DELETE") == [first]
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_reopening_comparison_preserves_both_new_choices_and_retires_the_old_set():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        options = [{"model": "A", "post": "Вариант А"}, {"model": "B", "post": "Вариант Б"}]
        try:
            add_draft(101, candidates=options)
            await adapter.send_for_approval("1", 101, None, "Черновик", resume=True)
            await core.on_action(adapter, "1", "show", 101, 1)
            assert set(api.mids("DELETE")) == {"m1", "m2"}
            assert set(api.messages) == {"m3", "m4"}
            await core.on_action(adapter, "1", "choose_1", 101, 1)
            assert set(api.mids("DELETE")) == {"m1", "m2", "m3", "m4"}
            assert set(api.messages) == {"m5"} and api.messages["m5"]["text"] == "Вариант Б"
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_failed_comparison_reopening_cleans_only_the_partial_copy(monkeypatch):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        options = [{"model": "A", "post": "Вариант А"}, {"model": "B", "post": "Вариант Б"}]
        try:
            add_draft(101, candidates=options)
            await adapter.send_for_approval("1", 101, None, "Черновик", resume=True)
            original = adapter._send

            async def send(*args, **kwargs):
                if args[1] == "Вариант Б":
                    raise RuntimeError("доставка прервана")
                return await original(*args, **kwargs)

            monkeypatch.setattr(adapter, "_send", send)
            with pytest.raises(RuntimeError, match="доставка прервана"):
                await core.on_action(adapter, "1", "show", 101, 1)
            await adapter.cleanup_stale_buttons()
            assert api.mids("DELETE") == ["m3"]
            assert set(api.messages) == {"m1", "m2"}
            assert {row[0] for row in core.db.execute("SELECT mid FROM max_approval_delivery")} == {"m1", "m2"}
        finally:
            await adapter.http.aclose()

    run(scenario())


@pytest.mark.parametrize("legacy", [False, True])
def test_refused_delete_of_replaced_card_uses_keyboard_fallback(legacy):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        try:
            add_draft(101)
            await adapter.send_for_approval("1", 101, None, "Прежняя версия", resume=True)
            core._set(101, attempts=2)
            api.delete_statuses["m1"] = 403
            if legacy:
                adapter._queue_ui_cleanup("delete", "m1", "1")
                await adapter.cleanup_stale_buttons()
            else:
                await adapter.send_for_approval("1", 101, None, "Новая версия", resume=True)
            assert api.mids("DELETE") == ["m1"]
            await adapter.cleanup_stale_buttons()
            assert "m1" in api.messages and "d:" not in json.dumps(api.messages["m1"]["attachments"])
            assert not core.db.execute("SELECT 1 FROM max_ui_cleanup WHERE mid='m1'").fetchone()
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_completed_approvals_are_removed_for_all_recipients_and_pending_cards_are_kept():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        adapter.admins.append("2")
        try:
            add_draft(101)
            add_draft(102, candidates=[{"model": "A", "post": "Вариант А"}, {"model": "B", "post": "Вариант Б"},
                                       {"model": "C", "error": "Варианта нет"}])
            add_draft(103)
            await adapter.send_for_approval("1", 101, None, "На публикацию", resume=True)
            await adapter.send_for_approval("2", 101, None, "На публикацию", resume=True)
            await adapter.send_for_approval("1", 102, None, "На отклонение", resume=True)
            await adapter.send_for_approval("1", 103, None, "Ожидает проверки")
            await adapter.publish(None, "Опубликованный пост")
            await adapter.notify("9", "Материал автора принят")
            api.messages["author-original"] = {"text": "Исходный материал"}
            # An interrupted comparison delivery still has its per-variant journal row.
            core.db.execute("DELETE FROM max_draft_recipient WHERE mid='m4'")
            core._set(101, status="published")
            core.scrub_published(core.get(101))
            core._set(102, status="deleted")

            await adapter.cleanup_stale_buttons()

            assert set(api.mids("DELETE")) == {"m1", "m2", "m3", "m4"}
            assert set(api.messages) == {"m5", "m6", "m7", "m8", "author-original"}
            assert [row[0] for row in core.db.execute("SELECT mid FROM max_draft_ui")] == ["m6"]
            assert {tuple(row) for row in core.db.execute("SELECT slot,mid FROM max_approval_delivery")} == {(2, "m5"), (-1, "m6")}
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_legacy_cleanup_verifies_private_approval_keyboard_and_ignores_malformed_responses():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        try:
            add_draft(101, status="published")  # legacy tombstone revision was reset by housekeeping
            rows = core.approval_rows(101, 3)
            keyboard = {"type": "inline_keyboard", "payload": {"buttons": [
                [{"type": "callback", "payload": f"w:workspace:{payload}"} for _, payload in row] for row in rows
            ]}}
            unrelated = {"type": "inline_keyboard", "payload": {"buttons": [
                [{"type": "callback", "payload": "d:pubstatus:101:1"}]
            ]}}
            for mid, attachments, chat_type in (("card", [keyboard], "dialog"), ("menu", [unrelated], "dialog"),
                                                 ("channel-post", [keyboard], "channel"), ("broken", [None], "dialog")):
                api.messages[mid] = {"text": mid, "attachments": attachments}
                api.recipients[mid] = {"chat_type": chat_type, "user_id": 1}
                track(mid, 101, attempt=3)
            track("missing", 101, attempt=3)

            await adapter.cleanup_stale_buttons()
            assert api.mids("DELETE") == ["card"]
            assert not core.db.execute("SELECT 1 FROM max_draft_ui WHERE mid='missing'").fetchone()
            assert core.db.execute("SELECT 1 FROM max_ui_cleanup WHERE mid='menu' AND op='strip_review'").fetchone()
            assert core.db.execute("SELECT 1 FROM max_ui_cleanup WHERE mid='broken' AND op='strip_review'").fetchone()
            assert not core.db.execute("SELECT 1 FROM max_ui_cleanup WHERE mid='channel-post'").fetchone()
            assert "channel-post" not in api.mids("PUT")
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_review_delete_retries_transient_errors_and_treats_not_found_as_success():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        try:
            add_draft(101, status="expired")
            track("card", 101, uid="1")
            api.delete_statuses["card"] = 503
            await adapter.cleanup_stale_buttons()
            row = core.db.execute("SELECT attempts,next_try FROM max_ui_cleanup WHERE mid='card'").fetchone()
            assert row["attempts"] == 1
            await adapter.cleanup_stale_buttons()
            assert api.mids("DELETE") == ["card"]
            assert core.db.execute("SELECT next_try FROM max_ui_cleanup WHERE mid='card'").fetchone()[0] == row["next_try"]
            core.db.execute("UPDATE max_ui_cleanup SET next_try=0 WHERE mid='card'")
            core.db.commit()
            api.delete_statuses["card"] = 404
            await adapter.cleanup_stale_buttons()
            assert api.mids("DELETE") == ["card", "card"]
            assert not core.db.execute("SELECT 1 FROM max_ui_cleanup").fetchone()
            assert not core.db.execute("SELECT 1 FROM max_draft_ui").fetchone()
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_forbidden_delete_falls_back_to_disabling_draft_buttons():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        try:
            add_draft(101)
            await adapter.send_for_approval("1", 101, None, "Карточка")
            core._set(101, status="deleted")
            api.delete_statuses["m1"] = 403
            await adapter.cleanup_stale_buttons()
            await adapter.cleanup_stale_buttons()
            await adapter.cleanup_stale_buttons()

            assert api.mids("DELETE") == ["m1"]
            assert api.mids("PUT") == ["m1"]
            assert api.messages["m1"]["text"] == "Карточка"
            assert api.messages["m1"]["attachments"][0]["payload"]["buttons"][0][0]["payload"] == "m:admin"
            assert not core.db.execute("SELECT 1 FROM max_ui_cleanup").fetchone()
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_cleanup_preserves_previous_review_during_revision_delivery_and_rollback():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        try:
            add_draft(101)
            await adapter.send_for_approval("1", 101, None, "Карточка")
            core._set(101, status="regenerating", attempts=2)
            await adapter.cleanup_stale_buttons()
            core._set(101, status="pending", attempts=1)
            await adapter.cleanup_stale_buttons()

            assert not api.mids("DELETE") and not api.mids("PUT")
            assert core.db.execute("SELECT 1 FROM max_draft_ui WHERE mid='m1'").fetchone()
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_previous_card_for_other_reviewer_stays_tracked_until_completion():
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        core.ADAPTERS["max"] = adapter
        adapter.admins.append("2")
        try:
            add_draft(101)
            await adapter.send_for_approval("1", 101, None, "Прежняя версия")
            core._set(101, attempts=2)
            await adapter.send_for_approval("2", 101, None, "Новая версия")
            adapter._queue_ui_cleanup("strip_draft", "m1")  # from an older worker
            await adapter.cleanup_stale_buttons()
            assert not api.mids("PUT") and not api.mids("DELETE")
            assert core.db.execute("SELECT 1 FROM max_draft_recipient WHERE mid='m1'").fetchone()
            ok, message = await core.on_action(adapter, "1", "ok", 101, 1)
            assert ok and "устаревший" in message

            core._set(101, status="deleted")
            await adapter.cleanup_stale_buttons()
            assert set(api.mids("DELETE")) == {"m1", "m2"}
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_impossible_cleanup_stops_after_fallback_retries(monkeypatch):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        try:
            add_draft(101, status="deleted")
            track("card", 101, uid="1")
            api.delete_statuses["card"] = 403
            await adapter.cleanup_stale_buttons()

            edits = []

            async def strip(prev, **kwargs):
                edits.append(prev["mid"])
                return False

            monkeypatch.setattr(adapter, "_strip_admin_button", strip)
            for _ in range(6):
                core.db.execute("UPDATE max_ui_cleanup SET next_try=0")
                core.db.commit()
                await adapter.cleanup_stale_buttons()

            assert api.mids("DELETE") == ["card"]
            assert edits == ["card"] * 5
            assert not core.db.execute("SELECT 1 FROM max_ui_cleanup").fetchone()
        finally:
            await adapter.http.aclose()

    run(scenario())


def test_review_cleanup_timeout_leaves_work_durably_scheduled(monkeypatch):
    async def scenario():
        api = ReviewApi()
        adapter = make(api)
        calls = []
        try:
            add_draft(101, status="published")
            track("card", 101, uid="1")

            async def stalled_call(method, path, **kwargs):
                calls.append(method)
                await asyncio.Event().wait()

            monkeypatch.setattr(adapter, "call", stalled_call)
            monkeypatch.setattr(max_, "REVIEW_CLEANUP_TIMEOUT", 0)
            await adapter.cleanup_stale_buttons()

            assert calls == ["DELETE"]
            assert [tuple(row) for row in core.db.execute("SELECT op,mid,attempts FROM max_ui_cleanup")] == [
                ("delete_review", "card", 1),
            ]
        finally:
            await adapter.http.aclose()

    run(scenario())
