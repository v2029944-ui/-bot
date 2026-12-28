import time
from unittest.mock import AsyncMock

from conftest import run
from test_admin_menu_button import Api, buttons
from test_restart_navigation import callback, connect
from test_workspace_settings import create
from test_workspace_settings import runtime as runtime

import core
import max_
import spaces


def seed(space):
    space.db.execute(
        "INSERT INTO drafts(id,status,platform,post,created,attempts) VALUES(1,'pending','max','Первый вариант',?,1)",
        (time.time(),),
    )
    space.db.commit()


def message(text, uid=1, *, photo=False):
    body = {"text": text, "attachments": [{"type": "image", "payload": {}}] if photo else []}
    return {"update_type": "message_created", "message": {"sender": {"user_id": uid}, "body": body}}


def test_switch_to_another_team_explicitly_cancels_edit_without_touching_draft(runtime, monkeypatch):
    ad, messages = runtime
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    seed(first)
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    run(ad.handle(callback(1, f"w:{first.id}:d:edit:1:1")))
    assert "исправленный текст" in messages[-1][1]

    run(ad.handle(callback(1, "w:0:m:pending:all")))
    with spaces.enter(first):
        assert core.WAITING_EDIT[("max", "1")] == (1, 1)
    run(ad.handle(callback(1, f"w:{second.id}:m:people")))
    assert "Ввод для поста в другой команде отменён" in messages[-1][1]
    with spaces.enter(first):
        assert ("max", "1") not in core.WAITING_EDIT
    run(ad.handle(spaces.stamp(message("Готовый текст после правки"))))
    assert first.db.execute("SELECT post FROM drafts WHERE id=1").fetchone()[0] == "Первый вариант"


def test_admin_navigation_stays_in_one_message_across_team_and_review_screens(runtime, monkeypatch):
    ad, _ = runtime
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    first = spaces.get(create(ad)["id"])
    seed(first)
    api = Api()
    connect(monkeypatch, api, [ad, first.memory["ADAPTERS"]["max"]])

    run(ad.handle({"update_type": "bot_started", "user": {"user_id": 1}}))
    mid = f"m{api.n}"
    for payload, heading in (
        ("w:0:m:spaces", "Команды и люди"),
        (f"w:0:m:space:{first.id}", f"Пространство: {first.name}"),
        (f"w:{first.id}:m:people", "Люди"),
        ("w:0:m:admin", "Управление ботом"),
        ("w:0:m:pending:all:0", "На проверке во всех пространствах"),
        ("w:0:m:admin", "Управление ботом"),
    ):
        run(ad.handle(callback(1, payload, mid)))
        assert heading in api.messages[mid]["text"]
    assert len(api.of("POST")) == 1
    assert all(call[2]["message_id"] == mid for call in api.of("PUT"))
    assert not api.of("DELETE")
    assert ad._ui("1")["menu"] == mid
    assert ad._ui("review-inbox:1")["menu"] is None
    with spaces.enter(first):
        assert first.memory["ADAPTERS"]["max"]._ui("1")["menu"] is None


def test_sender_with_multiple_teams_sends_without_a_picker(runtime, monkeypatch):
    ad, messages = runtime
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    for space in (first, second):
        with spaces.enter(space):
            core._add_person(core.ADAPTERS["max"], "77", "Сотрудник", "member")

    run(ad.handle({"update_type": "bot_started", "user": {"user_id": 77}}))
    assert messages[-1] == ("77", ad.HELLO, None)
    event = message("Материал с описанием", 77, photo=True)
    assert spaces.stamp(event)["message"]["_space"] == first.id

    core.db.execute("INSERT INTO prefs VALUES('max','77','submission_team',?)", (str(second.id),))
    core.db.commit()
    spaces.select_for_user("77", first.id)
    assert spaces.stamp(event)["message"]["_space"] == second.id
    run(ad.handle(callback(77, f"w:{first.id}:m:team_select")))
    assert "автоматически передаются администратору" in messages[-1][1] and messages[-1][2] is None
    assert spaces.stamp(event)["message"]["_space"] == second.id
    run(ad.handle(spaces.stamp(message("/team", 77))))
    assert not messages[-1][2]


def test_material_waiting_for_old_picker_is_reassigned_before_processing(runtime, monkeypatch):
    import json

    import max_queue

    ad, _ = runtime
    space = spaces.get(create(ad)["id"])
    own = space.memory["ADAPTERS"]["max"]
    with spaces.enter(space):
        core._add_person(own, "77", "Сотрудник", "member")
    event = message("Материал с описанием", 77, photo=True)
    event["message"].update(_space=0, _team_choice_required=True)
    db = spaces.root().db
    db.execute("INSERT INTO max_inbox(event_key,payload,created,space_id) VALUES(?,?,?,0)",
               ("legacy-picker", json.dumps(event), time.time()))
    db.commit()
    received = AsyncMock()
    monkeypatch.setattr(ad, "on_message", received)
    worker = max_queue.Worker(ad)

    assert run(worker.process_once())
    assert db.execute("SELECT space_id FROM max_inbox WHERE event_key='legacy-picker'").fetchone()[0] == space.id
    assert received.await_count == 0
    assert run(worker.process_once())
    assert received.await_args.args[0]["_space"] == space.id
    assert "_team_choice_required" not in received.await_args.args[0]


def test_successful_submission_sends_author_receipt_and_admin_review(runtime, monkeypatch, llm, png):
    ad, _ = runtime
    space = spaces.get(create(ad)["id"])
    own = space.memory["ADAPTERS"]["max"]
    secondary = spaces.get(create(ad, 22, -102)["id"])
    for team in (space, secondary):
        with spaces.enter(team):
            core._add_person(core.ADAPTERS["max"], "77", "Сотрудник", "member")
    api = Api()
    connect(monkeypatch, api, [ad, own])
    monkeypatch.setattr(max_.Max, "_download", AsyncMock(return_value=png))
    monkeypatch.setattr(max_.Max, "_cached_upload", AsyncMock(return_value="mock-upload"))
    run(ad.handle(spaces.stamp(message("Заменили деталь, проверили работу", 77, photo=True))))
    outgoing = api.of("POST")
    author = [msg[3] for msg in outgoing if msg[2].get("user_id") == "77"]
    assert author[0]["text"] == "Принято, готовлю пост…"
    assert "Передано на проверку" in author[1]["text"] and space.name in author[1]["text"]
    assert not buttons(author[1])
    assert "m1" in {request[2]["message_id"] for request in api.of("DELETE")}
    assert any(msg[2].get("user_id") == "1" and buttons(msg[3]) for msg in outgoing)


def test_global_status_and_material_errors_identify_the_scope(runtime, monkeypatch):
    ad, messages = runtime
    first = spaces.get(create(ad)["id"])
    second = spaces.get(create(ad, 22, -102)["id"])
    for space in (first, second):
        seed(space)
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    run(ad.handle(callback(1, f"w:{second.id}:m:status")))
    assert "Статус команды" in messages[-1][1] and "На согласовании: 1" in messages[-1][1]
    assert spaces.for_user("1") == second.id

    run(ad.handle(spaces.stamp(message("/status"))))
    assert "Общий статус бота" in messages[-1][1] and "На согласовании: 2" in messages[-1][1]
    assert spaces.for_user("1") == second.id

    db = spaces.root().db
    for space in (first, second):
        db.execute("INSERT INTO max_inbox(event_key,created,space_id,state,error) VALUES(?,?,?,'failed',?)",
                   (f"test-{space.id}", time.time(), space.id, "Одна и та же ошибка"))
    db.commit()
    run(ad.handle(callback(1, "w:0:m:inbox")))
    _, text, rows = messages[-1]
    for space in (first, second):
        assert space.name in text
        assert any(space.name in label and payload == f"m:inretry:test-{space.id}" for row in rows for label, payload in row)


def test_old_sender_callback_retires_private_keyboard_without_opening_menu(runtime, monkeypatch):
    import httpx

    from services.menus import input_rows

    ad, _ = runtime
    space = spaces.get(create(ad)["id"])
    own = space.memory["ADAPTERS"]["max"]
    core.db.execute("DELETE FROM max_ui")
    core.db.commit()
    with spaces.enter(space):
        core._add_person(own, "77", "Бывший администратор", "adm")
        core.WAITING_RULE.add(("max", "77"))
        old_cancel = input_rows(own, "77")[0][0][1]
        core._add_person(own, "77", "Участник", "member")
        assert core.input_rows(own, "77") is None
    spaces.select_for_user("77", space.id)

    class PrivateApi(Api):
        async def handler(self, request):
            if request.method == "GET" and request.url.path.startswith("/messages/"):
                mid = request.url.path.rsplit("/", 1)[-1]
                body = self.messages[mid]
                recipient = {"chat_type": "dialog", "user_id": 77} if mid != "group" else {"chat_type": "chat"}
                return httpx.Response(200, json={"body": {"mid": mid, **body}, "recipient": recipient})
            return await super().handler(request)

    api = PrivateApi()
    connect(monkeypatch, api, [ad, own])
    old_buttons = [
        [{"type": "callback", "text": "Правила", "payload": "w:0:m:rules"}],
        [{"type": "callback", "text": "Отмена", "payload": f"w:{space.id}:{old_cancel}"}],
        [{"type": "callback", "text": "Выбрать команду", "payload": "w:0:m:team_choices:0"}],
    ]
    for mid in ("old", "group"):
        api.messages[mid] = {"text": "Старые кнопки", "attachments": [
            {"type": "image", "payload": {"token": "test-photo"}},
            {"type": "inline_keyboard", "payload": {"buttons": old_buttons}},
        ]}
    for payload, mid in (("w:0:m:rules", "old"), (f"w:{space.id}:{old_cancel}", "old"),
                         (f"w:{space.id}:d:show:9:1", "group")):
        run(ad.handle(callback(77, payload, mid)))
        response = api.of("POST")[-1][3]
        assert core.SUBMISSION_HELP in response["text"] and not buttons(response)
    edits = api.of("PUT")
    assert [entry[2]["message_id"] for entry in edits] == ["old"]
    assert not buttons(edits[0][3])
    assert edits[0][3]["attachments"][0]["payload"]["token"] == "test-photo"
    assert spaces.for_user("77") == space.id
    with spaces.enter(space):
        assert run(core.on_menu(own, "77", old_cancel)) == (core.SUBMISSION_HELP, None)
        assert not run(core.on_text(own, "77", "Подпись к материалу"))



def test_configured_global_admins_override_owner_and_legacy_admin_roles(runtime, monkeypatch):
    ad, messages = runtime
    # Existing team from before MAX_ADMINS was enabled. Its owner keeps membership.
    sid = create(ad)["id"]
    run(spaces.close())
    ad.global_admin_only = True
    space = spaces.get(sid)
    own = space.memory["ADAPTERS"]["max"]
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    with spaces.enter(space):
        core._add_person(own, "77", "Прежний администратор", "adm")
        assert core.db.execute("SELECT role FROM people WHERE uid='77'").fetchone()[0] == "adm"
        assert own.admins == ["1"]
        assert core.role_of(own, "11") == core.role_of(own, "77") == "member"
        assert core.draft_recipients({"platform": "max"}, own) == ["1"]
        text, rows = run(core.on_menu(own, "1", "m:pset:77"))
        assert "участник" in text and not any("m:prole" in value for row in rows for _, value in row)
        assert "MAX_ADMINS" in run(core.on_menu(own, "1", "m:prole:adm:77"))[0]
        seed(space)

    for uid in (11, 77):
        run(ad.handle({"update_type": "bot_started", "user": {"user_id": uid}}))
        assert messages[-1] == (str(uid), own.HELLO, None)
        for action in ("m:admin", "m:post_settings", "d:show:1:1"):
            run(ad.handle(callback(uid, f"w:{space.id}:{action}")))
            assert core.SUBMISSION_HELP in messages[-1][1] and messages[-1][2] is None
        assert spaces.stamp(message("Фото с описанием", uid, photo=True))["message"]["_space"] == space.id
    run(ad.handle(callback(1, f"w:{space.id}:m:post_settings")))
    assert messages[-1][2]
