import httpx
import pytest
from conftest import run
from test_admin_menu_button import Api, buttons
from test_restart_navigation import callback, connect
from test_review_card_cleanup import ReviewApi
from test_workspace_settings import create, seed_service_only
from test_workspace_settings import runtime as runtime

import core
import max_
import spaces


def draft(db, did, post, created, *, status="pending", published_to="", attempts=1):
    db.execute("""INSERT INTO drafts (id,platform,author_id,post,created,status,published_to,attempts)
                  VALUES (?,'max','99',?,?,?,?,?)""", (did, post, created, status, published_to, attempts))
    db.commit()


def payloads(rows):
    return [payload for row in rows for _, payload in row]


def test_global_inbox_pages_across_workspaces_and_excludes_inactive_sources(runtime):
    ad, _ = runtime
    root_db = spaces.root().db
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    failed = spaces.get(create(ad, 33, -103)["id"])
    archived = spaces.get(create(ad, 44, -104)["id"])
    inaccessible = spaces.get(create(ad, 55, -105)["id"])
    inaccessible.memory["ADAPTERS"]["max"].admins.remove("1")
    root_db.execute("UPDATE workspaces SET state='failed' WHERE id=?", (failed.id,))
    root_db.execute("INSERT INTO archived_workspaces SELECT id,name,owner,max_channel,tg_channel FROM workspaces WHERE id=?",
                    (archived.id,))
    root_db.execute("DELETE FROM workspaces WHERE id=?", (archived.id,))
    root_db.commit()
    draft(root_db, 1, "Черновик №0", 1)
    draft(first.db, 1, "Первый черновик", 1, published_to="max:done", attempts=3)
    for did in range(1, 9):
        draft(second.db, did, f"Следующий черновик {did}", did)
    draft(second.db, 9, "Уже опубликовано", 1, status="published")
    for space in (failed, archived, inaccessible):
        draft(space.db, 1, "Скрытый черновик", 1)

    text, rows = run(core.on_menu(ad, "1", "m:pending:all"))
    assert "На проверке во всех пространствах: 10. Страница 1." in text
    assert "Основное (№0)" in text
    assert f"{first.name} (№{first.id})" in text and f"{second.name} (№{second.id})" in text
    assert "публикация не завершена" in text
    assert "Скрытый" not in text and "Уже опубликовано" not in text
    assert payloads(rows)[:4] == ["w:0:d:show:1:1", f"w:{first.id}:d:show:1:3",
                                  f"w:{first.id}:d:pubstatus:1:3", f"w:{second.id}:d:show:1:1"]
    assert rows[-3] == [("Далее →", "m:pending:all:1")]

    text, rows = run(core.on_menu(ad, "1", "m:pending:all:999"))
    assert "Страница 2." in text
    assert payloads(rows) == [f"w:{second.id}:d:show:7:1", f"w:{second.id}:d:show:8:1",
                             "m:pending:all:0", "m:pending:all:1", "m:pending:all:clear"]

    root_db.execute("INSERT INTO settings(key,value) VALUES('root_management_only','1')")
    root_db.commit()
    text, rows = run(core.on_menu(ad, "1", "m:pending:all"))
    assert "На проверке во всех пространствах: 9." in text
    assert "Черновик №0" not in text
    assert "w:0:d:show:1:1" not in payloads(rows)


def test_local_admin_can_only_list_and_open_own_workspace_drafts(runtime, monkeypatch):
    ad, _ = runtime
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    own, other = (space.memory["ADAPTERS"]["max"] for space in (first, second))
    draft(first.db, 1, "Черновик первой команды", 1)
    draft(second.db, 1, "Черновик второй команды", 1)
    with spaces.enter(first):
        assert "w:0:m:pending:all" not in payloads(core.menu_for(own, "11"))
        text, rows = run(core.on_menu(own, "11", "m:pending"))
        assert "Черновик первой команды" in text and "Черновик второй команды" not in text
        assert payloads(rows)[0] == "d:show:1:1"
        assert not run(core.on_menu(own, "11", "m:pending:all"))[1]

    api = Api()
    connect(monkeypatch, api, [ad, own, other])
    run(ad.handle(callback(11, "w:0:m:pending:all")))
    run(ad.handle(callback(11, f"w:{second.id}:d:show:1:1")))
    texts = [req[3]["text"] for req in api.of("POST")]
    assert texts and not any("Черновик" in text for text in texts)
    assert any("нет прав" in text for text in texts)


def test_global_inbox_stays_within_max_text_limit_with_long_emoji_fields(runtime):
    ad, _ = runtime
    space = spaces.get(create(ad)["id"])
    spaces.root().db.execute("UPDATE workspaces SET name=? WHERE id=?", ("🌐" * 80, space.id))
    spaces.root().db.commit()
    for did in range(1, 9):
        draft(space.db, did, "🔧" * 4000, did, published_to="max:done")
    space.db.execute("UPDATE drafts SET author_name=?", ("👤" * 40,))
    space.db.commit()
    text, rows = run(core.on_menu(ad, "1", "m:pending:all"))
    assert len(text.encode("utf-16-le")) // 2 <= 4000
    assert len(payloads(rows)) == 17


def test_global_callbacks_open_matching_drafts_without_switching_inbox_route(runtime, monkeypatch, request):
    ad, _ = runtime
    request.addfinalizer(lambda: ad._ui_set("review-inbox:1", menu=None))
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    draft(first.db, 1, "Черновик первой команды", 1)
    draft(second.db, 1, "Черновик второй команды", 2, published_to="max:done")
    spaces.select_for_user("1", first.id)
    key = ("max", "1")
    core.WAITING_EDIT[key] = (99, 2)
    with spaces.enter(first):
        core.WAITING_EDIT[key] = (1, 1)

    api = Api()
    connect(monkeypatch, api, [ad, first.memory["ADAPTERS"]["max"], second.memory["ADAPTERS"]["max"]])
    opened = []

    async def show(adapter, uid, did, photo, post, **kwargs):
        opened.append((adapter.workspace_id, uid, did, post))

    monkeypatch.setattr(max_.Max, "send_for_approval", show)
    run(ad.handle(callback(1, "w:0:m:pending:all")))
    inbox = api.of("POST")[-1][3]
    actions = {button["payload"] for button in buttons(inbox)}
    open_items = {action.rsplit(":", 1)[0]: action for action in actions if ":d:show:" in action}
    assert {"w:0:m:pending:all:0", f"w:{first.id}:d:show:1:1", f"w:{second.id}:d:show:1:1",
            f"w:{second.id}:d:pubstatus:1:1"} <= actions | open_items.keys()
    run(ad.handle(callback(1, "w:0:m:pending:all:0")))
    assert spaces.root().db.execute("SELECT sid FROM workspace_routes WHERE uid='1'").fetchone()[0] == first.id
    assert core.WAITING_EDIT[key] == (99, 2)
    with spaces.enter(first):
        assert core.WAITING_EDIT[key] == (1, 1)

    run(ad.handle(callback(1, open_items[f"w:{second.id}:d:show:1:1"])))
    assert opened == [(second.id, "1", 1, "Черновик второй команды")]
    run(ad.handle(callback(1, f"w:{second.id}:d:pubstatus:1:1")))
    assert second.name in api.of("POST")[-1][3]["text"]


@pytest.mark.parametrize("uid", [1, 11])
def test_team_card_keeps_global_inbox_shortcut_only_for_global_admin(runtime, monkeypatch, uid):
    ad, _ = runtime
    team = spaces.get(create(ad)["id"])
    draft(team.db, 1, "Черновик команды", 1)
    api = ReviewApi()
    connect(monkeypatch, api, [ad, team.memory["ADAPTERS"]["max"]])
    prefix = f"w:{team.id}:d:"
    inbox = "w:0:m:pending:all"

    async def scenario():
        await ad.handle(callback(uid, prefix + "show:1:1"))
        mid = f"m{api.n}"
        for step, action in enumerate(("change", "length", "change", "back")):
            payload = f"{prefix}{action}:1:1"
            assert payload in [b["payload"] for b in buttons(api.messages[mid])]
            event = callback(uid, payload, mid)
            event["callback"]["callback_id"] = f"edit-{step}"
            await ad.handle(event)
            assert [b["payload"] for b in buttons(api.messages[mid])].count(inbox) == int(uid == 1)
        if uid == 1:
            await ad.handle(callback(uid, inbox, mid))
            assert "На проверке во всех пространствах" in api.of("POST")[-1][3]["text"]
    run(scenario())


@pytest.mark.parametrize("global_view", [False, True])
def test_inbox_opens_each_draft_once_until_the_list_is_reopened(runtime, monkeypatch, global_view):
    import asyncio

    ad, _ = runtime
    team = spaces.get(create(ad)["id"])
    draft(team.db, 1, "Первый черновик", 1)
    other = spaces.get(create(ad, 22, -102)["id"]) if global_view else team
    second_id = 1 if global_view else 2
    draft(other.db, second_id, "Второй черновик", 2)
    api = ReviewApi()
    connect(monkeypatch, api, [ad, team.memory["ADAPTERS"]["max"], other.memory["ADAPTERS"]["max"]])
    core.db.execute("DELETE FROM max_ui")
    team.db.execute("DELETE FROM max_ui")
    core.db.commit()
    team.db.commit()
    uid = 1 if global_view else 11
    inbox = "w:0:m:pending:all" if global_view else f"w:{team.id}:m:pending"

    def card_count():
        return sum(any(":d:ok:" in b["payload"] for b in buttons(c[3])) for c in api.of("POST"))

    def action_for(mid, space, did):
        prefix = f"w:{space.id}:d:show:{did}:1:"
        return next(b["payload"] for b in buttons(api.messages[mid]) if b["payload"].startswith(prefix))

    async def press(payload, mid, event_id):
        event = callback(uid, payload, mid)
        event["callback"]["callback_id"] = event_id
        await ad.handle(event)

    async def scenario():
        await press(inbox, None, "first-list")
        mid = f"m{api.n}"
        first, second = action_for(mid, team, 1), action_for(mid, other, second_id)
        list_text = api.messages[mid]["text"]
        await asyncio.gather(*(press(first, mid, f"repeat-{n}") for n in range(4)))
        await press(first, None, "repeat-after-message-disappeared")
        assert card_count() == 1
        edited = next(body for _, _, params, body in api.of("PUT") if params["message_id"] == mid)
        remaining = [b["payload"] for b in buttons(edited)]
        assert first not in remaining and second in remaining
        assert edited["text"] == list_text
        await press(second, mid, "other-draft")
        assert card_count() == 2
        if global_view:
            remaining = buttons(api.messages[mid])
            assert second not in [b["payload"] for b in remaining]
            assert any(b["text"] == "🔄 Обновить список" for b in remaining)
        else:
            assert mid not in api.messages

        await press(inbox, None, "fresh-list")
        refreshed = (ad if global_view else team.memory["ADAPTERS"]["max"])
        with spaces.enter(None if global_view else team):
            new_mid = refreshed._ui(f"review-inbox:{uid}" if global_view else uid)["menu"]
        updated = action_for(new_mid, team, 1)
        assert updated != first
        await press(updated, new_mid, "reopen")
        assert card_count() == 3

    try:
        run(scenario())
    finally:
        ad._ui_set("review-inbox:1", menu=None)


def test_review_open_and_rapid_refresh_edit_one_message_even_when_delete_is_denied(runtime, monkeypatch, request):
    import asyncio

    ad, _ = runtime
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    request.addfinalizer(lambda: ad._ui_set("review-inbox:1", menu=None))

    class ApiWithoutDelete(Api):
        async def handler(self, request):
            if request.method == "DELETE":
                return httpx.Response(200, json={"success": False})
            return await super().handler(request)

    api = ApiWithoutDelete()
    connect(monkeypatch, api, [ad])

    async def scenario():
        await ad.handle(callback(1, "w:0:m:admin"))
        home = f"m{api.n}"
        action = next(button["payload"] for button in buttons(api.messages[home]) if button["text"] == "📋 На проверке")
        await ad.handle(callback(1, action, home))
        refresh = next(button["payload"] for button in buttons(api.messages[home]) if "Обновить список" in button["text"])
        await asyncio.gather(*(ad.handle(callback(1, refresh, home)) for _ in range(6)))
        assert len(api.of("POST")) == 1
        assert [req[2]["message_id"] for req in api.of("PUT")] == [home] * 7
        assert ad._ui("review-inbox:1")["menu"] == home
        assert ad._ui("1")["menu"] is None

        api.messages["old-list"] = dict(api.messages[home])
        await ad.handle(callback(1, refresh, "old-list"))
        assert len(api.of("POST")) == 1
        assert not buttons(api.messages["old-list"])
        assert ad._ui("review-inbox:1")["menu"] == home

    run(scenario())


@pytest.mark.parametrize("refusal", [403, 200])
def test_review_recreates_missing_or_uneditable_message(runtime, monkeypatch, request, refusal):
    ad, _ = runtime
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    ad._ui_set("review-inbox:1", menu="gone")
    request.addfinalizer(lambda: ad._ui_set("review-inbox:1", menu=None))

    class EditApi(Api):
        status = 404

        async def handler(self, request):
            if request.method == "PUT" and self.status is not None:
                return httpx.Response(self.status, json={"success": False})
            return await super().handler(request)

    api = EditApi()
    connect(monkeypatch, api, [ad])
    run(ad.handle(callback(1, "w:0:m:pending:all:0", "gone")))
    assert len(api.of("POST")) == 1
    api.status = refusal
    run(ad.handle(callback(1, "w:0:m:pending:all", "draft-card")))
    assert ad._ui("review-inbox:1")["menu"] == "m2"
    assert [call[2]["message_id"] for call in api.of("DELETE")] == ["m1"]
    api.status = None
    run(ad.handle(callback(1, "w:0:m:pending:all:0", "m2")))
    assert len(api.of("POST")) == 2
    assert [call[2]["message_id"] for call in api.of("PUT")] == ["m2"]



def test_bulk_clear_requires_admin_and_only_discards_the_confirmed_revisions(runtime, monkeypatch, request):
    ad, _ = runtime
    request.addfinalizer(lambda: ad._ui_set("review-inbox:1", menu=None))
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    own, other = (space.memory["ADAPTERS"]["max"] for space in (first, second))
    for did in range(1, 10):
        draft(first.db, did, f"Черновик {did}", did)
    draft(second.db, 1, "Черновик второй команды", 1)
    draft(second.db, 2, "Начатая публикация", 2, published_to="tg")
    draft(second.db, 3, "Неизвестный результат", 3, published_to="max?")
    draft(second.db, 4, "Часть уже отправлена", 4)
    second.db.execute("UPDATE drafts SET publish_progress=? WHERE id=4", ('{"tg":{"media":true}}',))
    second.db.commit()
    assert "нет прав" in run(core.on_menu(ad, "99", "m:pending:all:clear"))[0]
    with spaces.enter(first):
        assert "главному администратору" in run(core.on_menu(own, "11", "m:pending:all:clear"))[0]

    api = ReviewApi()
    connect(monkeypatch, api, [ad, own, other])

    async def scenario():
        with spaces.enter(first):
            await own.send_for_approval("1", 1, None, "Карточка к удалению")
        with spaces.enter(second):
            await other.send_for_approval("1", 1, None, "Карточка второй команды к удалению")
            await other.send_for_approval("1", 2, None, "Карточка активной публикации")
        await ad.notify("99", "Подтверждение от автора")
        await ad.handle(callback(1, "w:0:m:pending:all:0"))
        mid = f"m{api.n}"

        async def confirm_button():
            await ad.handle(callback(1, "w:0:m:pending:all:clear", mid))
            prompt = api.messages[mid]
            assert "Всего к удалению: 10" in prompt["text"]
            return next(button["payload"] for button in buttons(prompt) if button["text"] == "Да, удалить все")

        cancelled = await confirm_button()
        assert first.db.execute("SELECT COUNT(*) FROM drafts WHERE status='deleted'").fetchone()[0] == 0
        await ad.handle(callback(1, "w:0:m:pending:all:0", mid))
        await ad.handle(callback(1, cancelled, mid))
        assert "Подтверждение устарело" in api.messages[mid]["text"]

        left_screen = await confirm_button()
        await ad.handle(callback(1, "w:0:m:admin", mid))
        assert api.messages[mid]["text"] == "Управление ботом"
        await ad.handle(callback(1, left_screen, mid))
        assert "Подтверждение устарело" in api.messages[mid]["text"]
        assert first.db.execute("SELECT COUNT(*) FROM drafts WHERE status='deleted'").fetchone()[0] == 0

        confirmed = await confirm_button()
        draft(first.db, 10, "Новый черновик", 10)
        first.db.execute("UPDATE drafts SET attempts=2 WHERE id=2")
        first.db.execute("UPDATE drafts SET published_to='max?' WHERE id=3")
        first.db.commit()
        await ad.handle(callback(1, confirmed, mid))
        assert "Черновиков удалено: 8. Пропущено: 2." in api.messages[mid]["text"]
        assert {row[0] for row in first.db.execute("SELECT id FROM drafts WHERE status='pending'")} == {2, 3, 10}
        assert {row[0] for row in second.db.execute("SELECT id FROM drafts WHERE status='pending'")} == {2, 3, 4}
        await ad.handle(callback(1, confirmed, mid))
        assert "Подтверждение устарело" in api.messages[mid]["text"]
        assert first.db.execute("SELECT status FROM drafts WHERE id=10").fetchone()[0] == "pending"

        with spaces.enter(first):
            await own.cleanup_stale_buttons()
        with spaces.enter(second):
            await other.cleanup_stale_buttons()
        assert {"m1", "m2"} <= set(api.mids("DELETE"))
        assert {"m3", "m4", mid} <= set(api.messages)
        assert len(api.of("POST")) == 5

    run(scenario())



def test_cancel_command_invalidates_bulk_confirmation_in_management_panel(runtime, monkeypatch):
    ad, _ = runtime
    seed_service_only()
    space = spaces.get(create(ad)["id"])
    draft(space.db, 1, "На проверке", 1)
    api = Api()
    connect(monkeypatch, api, [ad])
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()

    async def scenario():
        await ad.handle(callback(1, "w:0:m:pending:all:clear"))
        prompt = ad._ui("review-inbox:1")["menu"]
        confirm = next(b["payload"] for b in buttons(api.messages[prompt]) if b["text"] == "Да, удалить все")
        await ad.on_message({"sender": {"user_id": 1}, "body": {"text": "/cancel"}})
        assert api.of("POST")[-1][3]["text"] == "Управление ботом"
        await ad.handle(callback(1, confirm, prompt))
        assert "Подтверждение устарело" in api.messages[prompt]["text"]
        assert space.db.execute("SELECT status FROM drafts WHERE id=1").fetchone()[0] == "pending"

    try:
        run(scenario())
    finally:
        ad._ui_set("review-inbox:1", menu=None)


@pytest.mark.parametrize("old_revision", [False, True])
def test_archiving_waits_for_terminal_card_cleanup(runtime, monkeypatch, old_revision):
    ad, _ = runtime
    child = spaces.get(create(ad)["id"])
    own = child.memory["ADAPTERS"]["max"]
    class ArchiveApi(ReviewApi):
        async def handler(self, request):
            if old_revision and request.method == "DELETE" and request.url.params.get("message_id") == "m1":
                return httpx.Response(403, json={"success": False})
            return await super().handler(request)

    api = ArchiveApi()
    connect(monkeypatch, api, [ad, own])
    draft(child.db, 1, "Черновик команды", 1)

    async def archive():
        _, rows = await core.on_menu(ad, "1", f"m:space_archive:{child.id}")
        result, _ = await core.on_menu(ad, "1", rows[0][0][1])
        return result

    async def scenario():
        with spaces.enter(child):
            await own.send_for_approval("1", 1, None, "Черновик для проверки")
            if old_revision:
                core._set(1, attempts=2)
                await own.send_for_approval("1", 1, None, "Новый вариант")
                # Existing ordinary deletion might otherwise sleep for hours.
                core.db.execute("UPDATE max_ui_cleanup SET next_try=9999999999 WHERE op='delete' AND mid='m1'")
                core.db.commit()
            card = f"m{api.n}"
            core._set(1, status="deleted")
        assert "ещё убирает закрытые карточки" in await archive()
        assert child.id in spaces.OPEN and card in api.messages
        with spaces.enter(child):
            await own.cleanup_stale_buttons()
            if old_revision:
                assert "m1" in api.messages
                await own.cleanup_stale_buttons()
                assert not any(b["payload"].startswith(f"w:{child.id}:d:") for b in buttons(api.messages["m1"]))
        assert card not in api.messages
        assert "перемещено в архив" in await archive()
        assert child.id not in spaces.OPEN

    run(scenario())
