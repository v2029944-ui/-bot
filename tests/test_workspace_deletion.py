"""Deletion tests use isolated workspace folders under the temporary test DATA_DIR."""
import sqlite3

import pytest
from conftest import run
from test_managed_teams import add_member, add_team
from test_managed_teams import managed as managed
from test_restart_navigation import callback
from test_workspace_settings import runtime as runtime
from test_workspace_settings import seed_legacy_archive

import core
import spaces
from services import workspace_deletion


def press(ad, payload, uid="1"):
    return run(core.on_menu(ad, uid, payload))


def confirm(ad, sid, archived=False, uid="1"):
    action = "space_delete_archived" if archived else "space_delete"
    text, rows = press(ad, f"m:{action}:{sid}", uid)
    assert "навсегда" in text and f"№{sid}" in text and "Восстановить" in text
    assert rows[0][0][0] == "Отмена" and "навсегда" in rows[1][0][0]
    return rows[1][0][1]


def test_delete_detaches_only_one_team_and_rejects_replay(managed):
    ad, _ = managed
    one = add_team(ad, "Первая\n-101")
    two = add_team(ad, "Вторая\n-101")
    sid, db = one.id, spaces.root().db
    for team in (one, two):
        add_member(team, "77")
        (team.folder / "photos" / "test.jpg").write_bytes(b"sample")
    run(ad.handle(callback(77, f"w:0:m:send_team:{sid}")))
    spaces.select_for_user("77", sid)
    spaces.WAITING_MEMBER.add((sid, "1"))
    db.execute("INSERT INTO max_inbox(event_key,space_id,state) VALUES('repeat',?,'done')", (sid,))
    db.execute("INSERT INTO max_handoff_failures(event_key,space_id) VALUES('old',?)", (sid,))
    db.commit()
    assert "space_archive" not in str(spaces.settings_card(sid))
    assert "m:spaces_archive" not in str(spaces.view())
    assert f"m:space_delete:{sid}" in str(spaces.settings_card(sid))
    previous = confirm(ad, sid, uid="2")
    payload = confirm(ad, sid)
    assert one.folder.is_dir()
    assert "удалено" in press(ad, payload)[0]
    assert not one.folder.exists() and sid not in spaces.OPEN
    assert not spaces.settings_record(sid) and not spaces.archived_record(sid)
    assert not db.execute("SELECT 1 FROM workspace_routes WHERE sid=?", (sid,)).fetchone()
    assert not db.execute("SELECT 1 FROM max_handoff_failures WHERE space_id=?", (sid,)).fetchone()
    assert db.execute("SELECT state FROM max_inbox WHERE event_key='repeat'").fetchone()[0] == "done"
    assert (sid, "1") not in spaces.WAITING_MEMBER
    assert spaces.submission_workspace("77") is None
    assert (two.folder / "photos" / "test.jpg").read_bytes() == b"sample"
    assert spaces.get(two.id) is two and "77" in two.memory["ADAPTERS"]["max"].allowed
    assert "устарело" in press(ad, payload)[0]
    assert "устарело" in press(ad, previous, "2")[0]
    new = add_team(ad, "Первая\n-101")
    assert new.id != sid and "77" not in new.memory["ADAPTERS"]["max"].allowed
    assert "устарело" in press(ad, payload)[0] and new.folder.exists()


def test_only_current_global_admin_can_confirm_and_never_for_root(managed):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    add_member(team, "77")
    assert "space_delete" not in str(spaces.settings_card(0))
    for value in ("0", "-1", "../1", "99999999999999", "²"):
        assert "space_apply" not in str(press(ad, "m:space_delete:" + value))
    assert "space_apply" not in str(press(ad, f"m:space_delete:{team.id}", "77"))
    with spaces.enter(team):
        assert "space_apply" not in str(press(core.ADAPTERS["max"], f"m:space_delete:{team.id}"))
    payload = confirm(ad, team.id)
    assert "устарело" in press(ad, payload, "2")[0]
    ad.global_admins = ["2"]
    core.refresh_people(ad)
    press(ad, payload)
    assert team.folder.exists() and spaces.get(team.id) is team


def test_cancellation_old_archive_and_changed_settings_are_safe(managed):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    sid = team.id
    assert "space_apply" not in str(press(ad, f"m:space_archive:{sid}"))
    state = spaces.settings_state()
    key = ("max", "1")
    state[key] = {"sid": sid, "archive": True, "payload": "m:space_apply:old",
                  "before": spaces.settings_values(spaces.settings_record(sid))}
    assert "устарело" in press(ad, "m:space_apply:old")[0]
    payload = confirm(ad, sid)
    press(ad, f"m:space:{sid}")
    assert "устарело" in press(ad, payload)[0]
    payload = confirm(ad, sid)
    state[key] = {**state[key], "expires": 1}
    assert "устарело" in press(ad, payload)[0]
    payload = confirm(ad, sid)
    db = spaces.root().db
    db.execute("UPDATE workspaces SET name='Другая' WHERE id=?", (sid,))
    db.commit()
    assert "изменилось" in press(ad, payload)[0]
    assert team.folder.exists() and spaces.get(sid) is team


def test_old_archive_can_be_deleted_without_reopening(managed):
    ad, _ = managed
    team = add_team(ad, "Архив\n-101")
    sid = team.id
    run(seed_legacy_archive(sid))
    assert "m:spaces_archive" in str(spaces.view())
    assert f"m:space_delete_archived:{sid}" in str(press(ad, "m:spaces_archive"))
    assert "space_apply" not in str(press(ad, f"m:space_delete:{sid}"))
    _, rows = press(ad, f"m:space_restore:{sid}", "2")
    restore = rows[0][0][1]
    payload = confirm(ad, sid, archived=True)
    assert "удалено" in press(ad, payload)[0]
    assert "устарело" in press(ad, restore, "2")[0]
    assert not spaces.archived_record(sid) and not team.folder.exists()
    assert "m:spaces_archive" not in str(spaces.view())


@pytest.mark.parametrize("busy", ["pending", "publishing", "regenerating", "active", "update", "failed",
                                  "processing", "handoff", "notice", "unrouted"])
def test_work_started_after_prompt_blocks_delete(managed, monkeypatch, busy):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    sid, db = team.id, spaces.root().db
    payload = confirm(ad, sid)
    if busy in ("pending", "publishing", "regenerating"):
        team.db.execute("INSERT INTO drafts(status,published_to) VALUES(?, 'unknown')", (busy,))
        team.db.commit()
    elif busy == "active":
        monkeypatch.setitem(spaces.ACTIVE, sid, 1)
    elif busy == "update":
        monkeypatch.setattr(spaces, "update_in_progress", lambda: True)
    elif busy == "handoff":
        db.execute("INSERT INTO max_actions(event_key,space_id,state) VALUES('x',?,'handoff')", (sid,))
    elif busy == "unrouted":
        db.execute("INSERT INTO max_actions(event_key,payload) VALUES('x',?)", ('{"_material_to_inbox":true}',))
    elif busy == "notice":
        db.execute("INSERT INTO max_handoff_notices(event_key,space_id) VALUES('x',?)", (sid,))
    else:
        db.execute("INSERT INTO max_inbox(event_key,space_id,state) VALUES('x',?,?)", (sid, busy))
    db.commit()
    result = press(ad, payload)[0]
    assert "Обновление" in result or "Завершите" in result
    assert spaces.get(sid) is team and team.folder.exists()
    assert "устарело" in press(ad, payload)[0]


def test_database_rollback_keeps_active_team_and_files(managed):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    db = spaces.root().db
    db.execute("""CREATE TEMP TRIGGER reject_purge BEFORE INSERT ON settings
                  WHEN NEW.key GLOB 'workspace_purge:*' BEGIN SELECT RAISE(ABORT, 'busy'); END""")
    try:
        assert "отменено" in press(ad, confirm(ad, team.id))[0]
    finally:
        db.execute("DROP TRIGGER reject_purge")
        db.commit()
    assert spaces.settings_record(team.id) and team.folder.exists()
    assert spaces.get(team.id) is team and team.db.execute("SELECT 1").fetchone()[0] == 1


def test_failed_cleanup_is_durable_and_retries_only_the_original_folder(managed, monkeypatch):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    other = add_team(ad, "Юг\n-102")
    sid = team.id

    def fail(folder):
        assert folder == team.folder.resolve()
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(workspace_deletion.shutil, "rmtree", fail)
        assert "ещё не удалены" in press(ad, confirm(ad, sid))[0]
    assert not spaces.settings_record(sid) and team.folder.exists()
    with pytest.raises(sqlite3.ProgrammingError):
        team.db.execute("SELECT 1")
    with monkeypatch.context() as patch:
        patch.setattr(workspace_deletion, "_folder", lambda sid: (other.folder, "different"))
        run(workspace_deletion.retry_pending())
    assert other.folder.exists() and team.folder.exists()
    run(workspace_deletion.retry_pending())
    assert other.folder.exists() and not team.folder.exists()
    assert not spaces.root().db.execute("SELECT 1 FROM settings WHERE key GLOB 'workspace_purge:*'").fetchone()


def test_rejects_unsafe_path_without_touching_any_space(managed, monkeypatch):
    ad, _ = managed
    team = add_team(ad, "Север\n-101")
    folder = team.folder.resolve()
    original = type(folder).is_symlink
    monkeypatch.setattr(type(folder), "is_symlink", lambda path: path == folder or original(path))
    assert "отменено" in press(ad, confirm(ad, team.id))[0]
    assert folder.exists() and spaces.settings_record(team.id)
