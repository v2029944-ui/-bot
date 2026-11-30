from conftest import run
from test_admin_menu_button import Api, buttons
from test_restart_navigation import callback, connect
from test_workspace_settings import create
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
    assert rows[-2] == [("Далее →", "m:pending:all:1")]

    text, rows = run(core.on_menu(ad, "1", "m:pending:all:999"))
    assert "Страница 2." in text
    assert payloads(rows) == [f"w:{second.id}:d:show:7:1", f"w:{second.id}:d:show:8:1",
                             "m:pending:all:0", "m:pending:all:1"]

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
    assert {"w:0:m:pending:all:0", f"w:{first.id}:d:show:1:1", f"w:{second.id}:d:show:1:1",
            f"w:{second.id}:d:pubstatus:1:1"} <= {button["payload"] for button in buttons(inbox)}
    run(ad.handle(callback(1, "w:0:m:pending:all:0")))
    assert spaces.root().db.execute("SELECT sid FROM workspace_routes WHERE uid='1'").fetchone()[0] == first.id
    assert core.WAITING_EDIT[key] == (99, 2)
    with spaces.enter(first):
        assert core.WAITING_EDIT[key] == (1, 1)

    run(ad.handle(callback(1, f"w:{second.id}:d:show:1:1")))
    assert opened == [(second.id, "1", 1, "Черновик второй команды")]
    run(ad.handle(callback(1, f"w:{second.id}:d:pubstatus:1:1")))
    assert second.name in api.of("POST")[-1][3]["text"]


def test_review_open_and_rapid_refresh_edit_one_message_even_when_delete_is_denied(runtime, monkeypatch, request):
    import asyncio

    import httpx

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


def test_review_recreates_missing_message_but_does_not_post_when_edit_denied(runtime, monkeypatch, request):
    import httpx

    ad, _ = runtime
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    ad._ui_set("review-inbox:1", menu="gone")
    request.addfinalizer(lambda: ad._ui_set("review-inbox:1", menu=None))

    class EditApi(Api):
        status = 404

        async def handler(self, request):
            if request.method == "PUT":
                return httpx.Response(self.status, json={"success": False})
            return await super().handler(request)

    api = EditApi()
    connect(monkeypatch, api, [ad])
    run(ad.handle(callback(1, "w:0:m:pending:all:0", "gone")))
    assert len(api.of("POST")) == 1
    api.status = 403
    run(ad.handle(callback(1, "w:0:m:pending:all:0", "m1")))
    assert ad._ui("review-inbox:1")["menu"] == "m1"
    assert sum("На проверке во всех пространствах" in post[3]["text"] for post in api.of("POST")) == 1
