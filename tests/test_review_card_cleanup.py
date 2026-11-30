import asyncio
import json

import httpx
from conftest import run
from test_admin_menu_button import Api, make

import core
import max_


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


def track(mid, did, attempt=1, uid=None):
    core.db.execute("INSERT INTO max_draft_ui VALUES (?,?,?)", (mid, did, attempt))
    if uid is not None:
        core.db.execute("INSERT INTO max_draft_recipient VALUES (?,?)", (mid, uid))
    core.db.commit()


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
            assert [tuple(row) for row in core.db.execute("SELECT slot,mid FROM max_approval_delivery")] == [(2, "m5")]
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
