"""Пространства под управлением MAX_ADMINS и выбор получателя материала."""
from unittest.mock import AsyncMock

import pytest
from conftest import run
from test_admin_menu_button import Api, buttons
from test_navigation_audit import message
from test_restart_navigation import callback, connect
from test_review_media import handoff
from test_workspace_settings import create, preview, seed_service_only
from test_workspace_settings import runtime as runtime

import core
import max_
import max_queue
import spaces
import tg


@pytest.fixture
def managed(runtime, monkeypatch):
    ad, _ = runtime
    ad.global_admin_only = True
    ad.global_admins = ["1", "2"]
    core.refresh_people(ad)
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    seed_service_only()
    return runtime


def add_team(ad, text, uid="1"):
    help_text, _ = run(core.on_menu(ad, uid, "m:space_add"))
    assert "владельц" not in help_text.lower()
    assert run(core.on_text(ad, uid, text))
    assert uid not in spaces.WAITING_CREATE
    return spaces.OPEN[max(spaces.OPEN)]


def add_member(space, uid):
    with spaces.enter(space):
        ad = core.ADAPTERS["max"]
        run(core.on_menu(ad, "1", "m:member"))
        run(core.on_text(ad, "1", uid))
        assert core.role_of(ad, uid) == "member"


def test_multiple_teams_from_same_admin_without_owner(managed, monkeypatch):
    ad, messages = managed
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    monkeypatch.setattr(tg.Telegram, "resolve_channel_id", AsyncMock(return_value="-203"))
    first = add_team(ad, "Север\n-101, -102\n-201, @company_news")
    assert messages[-1][0] == "1" and "m:space_add" in str(messages[-1][2])
    assert "владел" not in messages[-1][1].lower() and "None" not in messages[-1][1]
    second = add_team(ad, "Юг\n-101")
    third = add_team(ad, "Запад\n-103\n-", "2")
    assert {uid for uid, _, _ in messages} == {"1", "2"}
    assert len({s.folder for s in (first, second, third)}) == 3
    assert first.memory["ADAPTERS"]["tg"].channel == "-201,-203"
    assert "tg" not in second.memory["ADAPTERS"]
    for space in (first, second, third):
        row = spaces.settings_record(space.id)
        assert row["owner"] is None and row["state"] == "ready"
        adapter = space.memory["ADAPTERS"]["max"]
        assert adapter.base_employees == [] and adapter.allowed == {"1", "2"}
        with spaces.enter(space):
            assert core.draft_recipients({"platform": "max"}, adapter) == ["1", "2"]
    add_member(first, "77")
    assert second.memory["ADAPTERS"]["max"].allowed == {"1", "2"}
    assert messages[-1][0] == "77" and not messages[-1][2]
    run(spaces.close())
    for sid in (first.id, second.id, third.id):
        assert spaces.get(sid).memory["ADAPTERS"]["max"].admins == ["1", "2"]
    assert spaces.submission_workspace("77") == first.id


def test_edit_restore_and_old_owner_buttons(managed):
    ad, _ = managed
    sid = add_team(ad, "Север\n-101").id
    _, rows = run(core.on_menu(ad, "1", f"m:space_fields:{sid}"))
    assert ":owner" not in str(rows) and "max_channel" in str(rows)
    run(core.on_menu(ad, "1", f"m:space_edit:{sid}:owner"))
    assert not spaces.settings_state().get(("max", "1"))
    save = preview(ad, sid, "Север 2\n-101,-102")
    assert "сохранены" in run(core.on_menu(ad, "1", save))[0]
    assert spaces.OPEN[sid].memory["ADAPTERS"]["max"].allowed == {"1", "2"}
    add_member(spaces.OPEN[sid], "77")
    for action in ("archive", "restore"):
        _, rows = run(core.on_menu(ad, "1", f"m:space_{action}:{sid}"))
        result, _ = run(core.on_menu(ad, "1", rows[0][0][1]))
        assert (sid in spaces.OPEN) == (action == "restore"), result
    assert spaces.settings_values(spaces.settings_record(sid)) == ["Север 2", None, "-101,-102", None]
    assert spaces.OPEN[sid].memory["ADAPTERS"]["max"].allowed == {"1", "2", "77"}


def test_old_workspace_keeps_owner_and_old_confirmation_cannot_transfer_it(runtime):
    ad, _ = runtime
    sid = create(ad)["id"]
    old = preview(ad, sid, "Старое имя\n22\n-101\n-")
    ad.global_admin_only = True
    assert "заново" in run(core.on_menu(ad, "1", old))[0]
    save = preview(ad, sid, "Новое имя\n-101,-102")
    assert "сохранены" in run(core.on_menu(ad, "1", save))[0]
    assert spaces.settings_record(sid)["owner"] == "11"
    assert spaces.OPEN[sid].memory["ADAPTERS"]["max"].allowed == {"1", "11"}
    assert "владел" not in spaces.settings_card(sid)[0].lower()
    assert add_team(ad, "Вторая\n-101").id != sid


def test_retry_failed_creation_and_reject_duplicate(managed, monkeypatch):
    ad, messages = managed
    form = "Север\n-101"
    with monkeypatch.context() as patch:
        patch.setattr(spaces, "get", lambda sid: (_ for _ in ()).throw(OSError("simulated")))
        run(core.on_menu(ad, "1", "m:space_add"))
        run(core.on_text(ad, "1", form))
    assert "1" in spaces.WAITING_CREATE
    run(core.on_text(ad, "1", form))
    assert len(spaces.OPEN) == 1
    run(core.on_menu(ad, "1", "m:space_add"))
    run(core.on_text(ad, "1", form))
    assert "уже есть" in messages[-1][1]
    assert core.db.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 1


def test_admin_menu_shows_review_controls_and_sender_can_still_choose_team(managed):
    ad, messages = managed
    teams = [add_team(ad, "Север\n-101"), add_team(ad, "Юг\n-102")]
    for team in teams:
        add_member(team, "77")

    run(ad.handle(spaces.stamp(message("/admin", 1))))
    assert [action for row in messages[-1][2] for _, action in row] == [
        "m:pending:all:0", "m:spaces", "m:common_rules", "m:service",
    ]
    run(ad.handle(spaces.stamp(message("/menu", 77))))
    assert [action for row in messages[-1][2] for _, action in row] == [
        f"w:0:m:send_team:{team.id}" for team in teams
    ]


def test_team_selection_is_private_persistent_and_separate_from_admin_navigation(managed):
    ad, messages = managed
    first = add_team(ad, "Север\n-101")
    second = add_team(ad, "Юг\n-102")
    other = add_team(ad, "Скрытая\n-103")
    add_member(first, "77")
    add_member(second, "77")
    assert "Скрытая" not in str(messages[-1][2]) and "Юг" in str(messages[-1][2])
    photo = message("Материал с описанием", 77, photo=True)
    assert spaces.stamp(photo)["message"]["_workspace_selection_required"]
    run(ad.handle(spaces.stamp(photo)))
    assert "ещё раз" in messages[-1][1] and "Скрытая" not in str(messages[-1][2])
    run(ad.handle(spaces.stamp(message("/team", 77))))
    actions = [p for row in messages[-1][2] for _, p in row]
    assert actions == [f"w:0:m:send_team:{s.id}" for s in (first, second)]
    run(ad.handle(callback(77, actions[1])))
    frozen = spaces.stamp(photo)["message"]
    assert frozen["_space"] == second.id
    run(ad.handle(callback(77, f"w:0:m:send_team:{other.id}")))
    assert "недоступна" in messages[-1][1] and spaces.submission_workspace("77") == second.id
    run(ad.handle(callback(77, actions[0])))
    assert frozen["_space"] == second.id and spaces.stamp(photo)["message"]["_space"] == first.id
    with spaces.enter(second):
        core._remove_person(core.ADAPTERS["max"], "77", "Убрали")
    run(ad.handle(callback(77, actions[1])))
    assert "недоступна" in messages[-1][1] and spaces.submission_workspace("77") == first.id
    spaces.select_for_user("1", other.id)
    with spaces.enter(other):
        core.WAITING_MEDIA[("max", "1")] = {"did": 5}
    run(ad.handle(callback(1, actions[1])))
    assert spaces.for_user("1") == other.id
    assert spaces.stamp(message("Материал", 1, photo=True))["message"]["_space"] == second.id
    run(spaces.close())
    for sid in (first.id, second.id, other.id):
        spaces.get(sid)
    assert spaces.submission_workspace("77") == first.id and spaces.submission_workspace("1") == second.id
    assert "77" not in spaces.get(first.id).memory["ADAPTERS"]["max"].admins


def test_no_create_permission_for_sender_and_no_fallback_if_admin_removed(managed):
    ad, _ = managed
    space = add_team(ad, "Север\n-101")
    add_member(space, "77")
    run(core.on_menu(ad, "77", "m:space_add"))
    assert "77" not in spaces.WAITING_CREATE
    run(spaces.close())
    ad.global_admin_only = False
    ad.global_admins = []
    with pytest.raises(ValueError, match="MAX_ADMINS"):
        spaces.get(space.id)
    assert space.id not in spaces.OPEN


def test_old_form_cannot_silently_swap_the_max_and_telegram_ids(managed, monkeypatch):
    ad, messages = managed
    monkeypatch.setenv("TG_TOKEN", "123456:ABCDEF")
    run(core.on_menu(ad, "1", "m:space_add"))
    run(core.on_text(ad, "1", "Север\n12345\n-101"))
    assert "ID владельца" in messages[-1][1]
    assert not spaces.OPEN and "1" in spaces.WAITING_CREATE
    run(core.on_text(ad, "1", "Север\nMAX=12345\n-101"))
    row = spaces.settings_record(next(iter(spaces.OPEN)))
    assert (row["owner"], row["max_channel"], row["tg_channel"]) == (None, "12345", "-101")


def test_global_admin_already_owns_team_can_create_and_configure_root(runtime, monkeypatch):
    ad, _ = runtime
    monkeypatch.setattr(max_.Max, "call", AsyncMock(return_value={}))
    sid = create(ad, owner=1)["id"]
    ad.global_admin_only = True
    second = add_team(ad, "Вторая\n-102")
    save = preview(ad, 0, "Главная\n-103")
    assert "сохранены" in run(core.on_menu(ad, "1", save))[0]
    assert set(spaces.submission_teams("1")) == {0, sid, second.id}
    run(ad.handle(callback(1, "w:0:m:send_team:0")))
    assert spaces.stamp(message("Материал", 1, photo=True))["message"]["_space"] == 0


def test_archived_selection_requires_confirming_another_team(managed):
    ad, messages = managed
    first = add_team(ad, "Север\n-101")
    second = add_team(ad, "Юг\n-102")
    for team in (first, second):
        add_member(team, "77")
    spaces.select_for_user("77", first.id)
    old = f"w:0:m:send_team:{first.id}"
    run(ad.handle(callback(77, old)))
    _, rows = run(core.on_menu(ad, "1", f"m:space_archive:{first.id}"))
    run(core.on_menu(ad, "1", rows[0][0][1]))
    assert first.id not in spaces.OPEN
    photo = message("Материал", 77, photo=True)
    assert spaces.stamp(photo)["message"]["_workspace_selection_required"]
    run(ad.handle(callback(77, old)))
    assert "недоступна" in messages[-1][1]
    run(ad.handle(spaces.stamp(message("/team", 77))))
    assert "Юг" in str(messages[-1][2]) and "Север" not in str(messages[-1][2])
    run(ad.handle(callback(77, messages[-1][2][0][0][1])))
    assert spaces.stamp(photo)["message"]["_space"] == second.id


def test_picker_buttons_and_queued_draft_stay_in_the_chosen_team(runtime, monkeypatch, llm, png):
    ad, _ = runtime
    ad.global_admin_only = True
    seed_service_only()
    first = add_team(ad, "Север\n-101")
    second = add_team(ad, "Юг\n-102")
    for team in (first, second):
        add_member(team, "77")
    api = Api()
    connect(monkeypatch, api, [ad, first.memory["ADAPTERS"]["max"], second.memory["ADAPTERS"]["max"]])
    monkeypatch.setattr(max_.Max, "_download", AsyncMock(return_value=png))
    monkeypatch.setattr(max_.Max, "_cached_upload", AsyncMock(return_value="mock-upload"))

    run(ad.handle(spaces.stamp(message("/team", 77))))
    mid = f"m{api.n}"
    choices = buttons(api.messages[mid])
    assert [button["payload"] for button in choices] == [f"w:0:m:send_team:{t.id}" for t in (first, second)]
    run(ad.handle(callback(77, choices[1]["payload"], mid)))
    photo = message("Заменили деталь и проверили работу", 77, photo=True)
    photo["message"]["body"]["mid"] = "team-choice-photo"
    assert run(handoff(ad, photo))["_space"] == second.id
    run(ad.handle(callback(77, choices[0]["payload"], mid)))
    assert spaces.submission_workspace("77") == first.id
    assert run(max_queue.Worker(ad).process_once())
    for workspace, count in ((spaces.root(), 0), (first, 0), (second, 1)):
        assert workspace.db.execute("SELECT COUNT(*) FROM drafts WHERE author_id='77'").fetchone()[0] == count
    assert any(c[2].get("user_id") == "1" and buttons(c[3]) for c in api.of("POST"))
