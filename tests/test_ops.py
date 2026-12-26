"""Пауза, уведомления, роли, обновление с GitHub, скрипты updater.py и entrypoint.sh."""
import asyncio
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import FakeAdapter, draft_id, run

import core
import ops

S = types.SimpleNamespace
ROOT = Path(__file__).resolve().parents[1]


def admin_adapter(name="tg", approvers=("1", "2"), admins=("1",)):
    a = FakeAdapter(name, list(approvers), admins=list(approvers))
    a.admins = list(admins)
    core.ADAPTERS[name] = a
    core.refresh_people(a)
    return a


def ts(y, m, d, h, tz_hours=5):
    """Метка времени для локального часа в часовом поясе UTC+tz_hours (Екатеринбург = +5)."""
    return datetime(y, m, d, h - tz_hours, 0, tzinfo=UTC).timestamp()


# ---------- уведомления ----------
def test_legacy_notification_buttons_cannot_change_delivery():
    adapter = admin_adapter()
    assert all(action != "m:notif" for row in core.menu_for(adapter, "1") for _, action in row)
    for payload in ("m:notif", "m:nset:defer", "m:nset:muted"):
        text, rows = run(core.on_menu(adapter, "1", payload))
        assert "сразу со звуком" in text
        assert rows == core.menu_for(adapter, "1")
        text, rows = run(core.on_menu(adapter, "2", payload))
        assert text == core.SUBMISSION_HELP and not rows
    assert not core.db.execute("SELECT 1 FROM prefs WHERE key='notify_mode'").fetchone()


@pytest.mark.parametrize("old_mode", ["defer", "muted", "silent"])
def test_drafts_and_notices_use_sound_outside_legacy_work_hours(tg, llm, png, monkeypatch, old_mode):
    tg.admins = ["1"]
    now = ts(2026, 10, 25, 22)
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setenv("NOTIFY_HOURS", "10-18")
    monkeypatch.setenv("NOTIFY_DAYS", "1-5")
    monkeypatch.setenv("NOTIFY_DEFAULT", old_mode)
    core.db.execute("INSERT INTO prefs VALUES('tg','1','notify_mode',?)", (old_mode,))
    core.db.commit()
    did = run(core.submit(tg, "9", "Анна", "Заменили фильтр", png))
    assert [o[1] for o in tg.sent("approval")] == ["1"]
    assert not core.db.execute("SELECT 1 FROM deferred").fetchone()
    core._set(did, last_sent=now - 6.5 * 86400)
    ops.set_setting("paused", "1")
    assert run(core.remind_once()) == 1
    assert run(core.warn_expiring_once()) == 1
    assert not tg.sent("silent")


def test_legacy_deferred_draft_is_sent_with_sound_once_and_resolved_drafts_are_dropped(tg, llm, png):
    tg.admins = ["1"]
    delivered = run(core.submit(tg, "9", "Анна", "Заменили масло", png))
    cancelled = run(core.submit(tg, "9", "Анна", "Заменили фильтр", png))
    for did in (delivered, cancelled):
        ops.enqueue(tg, "1", did)
    core._set(cancelled, status="deleted")
    core.db.execute("INSERT INTO prefs VALUES('tg','1','notify_mode','defer')")
    core.db.commit()
    tg.out.clear()
    now = ts(2026, 10, 25, 22)
    assert run(ops.flush_deferred(now)) == 1
    assert run(ops.flush_deferred(now)) == 0
    assert [o[2] for o in tg.sent("approval")] == [delivered]
    assert not tg.sent("silent")
    assert core.get(delivered)["last_sent"] == now


def test_actor_gets_new_variant_immediately(tg, llm, png):
    did = run(core.submit(tg, "9", "Анна", "Заменили масло и фильтры", png))
    before = len(tg.sent("approval"))
    run(core.on_action(tg, "1", "regen", did, 1))
    assert [o[1] for o in tg.sent("approval")[before:]] == ["1", "2"]


# ---------- пауза ----------
def test_old_pause_buttons_do_not_change_state():
    a = admin_adapter()
    for payload in ("m:pause", "m:pauseset:1", "m:pauseset:0"):
        text, rows = run(core.on_menu(a, "1", payload))
        assert "больше не поддерживается" in text and rows is None
        assert ops.get_setting("paused", "0") == "0"


# ---------- роли ----------
def make_person(a, uid, name, role):
    core._add_person(a, uid, name, role)


def test_admin_changes_roles_with_confirmation():
    a = admin_adapter()
    make_person(a, "77", "Иван", "emp")
    text, rows = run(core.on_menu(a, "1", "m:pset:77"))
    assert "сейчас: участник" in text and [b[1] for b in rows[0]] == ["m:prole:member:77", "m:prole:adm:77"]
    text, rows = run(core.on_menu(a, "1", "m:prole:adm:77"))
    assert "администратор" in text and rows[0][0][1].startswith("m:proleok:adm:77:") and "добавляет и убирает людей" in text
    assert "77" not in a.admins  # без подтверждения ничего не изменилось
    run(core.on_menu(a, "1", rows[0][0][1]))
    assert "77" in a.admins and "77" in a.approvers and core.role_of(a, "77") == "adm"
    assert any(o[1] == "77" and "роль изменена" in o[2] and o[3] == [[("⚙️ Меню админа", "m:admin")]] for o in a.sent("menu"))
    assert is_admin_menu_visible(a, "77")
    _, rows = run(core.on_menu(a, "77", "m:prole:member:77"))
    run(core.on_menu(a, "77", rows[0][0][1]))  # сам себя понизил: другой админ остался
    assert "77" not in a.admins and "77" in a.allowed and "77" not in a.approvers
    assert any(o[1] == "77" and core.SUBMISSION_HELP in o[2] and o[3] is None for o in a.sent("menu"))


def is_admin_menu_visible(a, uid):
    return ("👥 Люди", "m:people") in [b for r in core.menu_for(a, uid) for b in r]


def test_cannot_demote_last_admin_and_env_people_are_fixed():
    a = admin_adapter(admins=())  # админов в настройках нет
    make_person(a, "77", "Иван", "adm")
    assert a.admins == ["77"]
    text, _ = run(core.on_menu(a, "77", "m:prole:emp:77"))
    assert "последнего администратора" in text
    run(core.on_menu(a, "77", "m:proleok:emp:77"))
    assert a.admins == ["77"]
    # администратор из настроек в списке «из настроек» и кнопки смены роли у него нет
    b = admin_adapter("max", approvers=("5",), admins=("5",))
    text, rows = run(core.on_menu(b, "5", "m:people"))
    assert "id 5) — из настроек" in text and not any("m:pset:5" == x[1] for r in rows for x in r)
    assert "подтверждение больше не действует" in run(core.on_menu(b, "5", "m:proleok:emp:5"))[0]  # такого человека нет в базе


# ---------- обновление ----------
def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()


@pytest.fixture
def repos(tmp_path):
    """origin (как GitHub) и рабочая копия (как /app/code на сервере)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "main.py").write_text("print('v1')\n")
    (origin / "requirements.txt").write_text("httpx\n")
    (origin / "compatibility.json").write_text(json.dumps({"read_versions": [1], "write_version": 1}))
    git(origin, "add", "."), git(origin, "commit", "-qm", "первая версия")
    code = tmp_path / "code"
    git(tmp_path, "clone", "-q", str(origin), str(code))
    return origin, code


def push_version(origin, text, msg):
    (origin / "main.py").write_text(text)
    git(origin, "add", "."), git(origin, "commit", "-qm", msg)


def run_updater(code, data, test_cmd, *extra, env=None):
    p = subprocess.run([sys.executable, str(ROOT / "updater.py"), *extra], capture_output=True, text=True,
                       env={**os.environ, "CODE_DIR": str(code), "DATA_DIR": str(data), "UPDATE_TEST_CMD": test_cmd,
                            "GITHUB_BRANCH": "main", **(env or {})})
    assert p.returncode == 0, p.stderr
    f = data / "update_result.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def test_updater_applies_new_version_when_tests_pass(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    (data / "update_request.json").write_text(json.dumps({"platform": "tg", "uid": "1"}))
    push_version(origin, "print('v2')\n", "вторая версия")
    r = run_updater(code, data, shlex.join([sys.executable, "-c", "pass"]))
    assert r["status"] == "ok" and "вторая версия" in r["commit"] and (r["platform"], r["uid"]) == ("tg", "1")
    assert (code / "main.py").read_text() == "print('v2')\n"
    state = json.loads((data / "update_state.json").read_text())
    assert state["status"] == "probation" and state["prev"] != state["new"]
    assert not (data / "update_request.json").exists()


def test_updater_keeps_old_version_when_tests_fail(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    push_version(origin, "сломано(\n", "плохая версия")
    r = run_updater(code, data, shlex.join([sys.executable, "-c", "import sys; print('FAILED test_x'); sys.exit(1)"]))
    assert r["status"] == "tests_failed" and "FAILED test_x" in r["detail"]
    assert (code / "main.py").read_text() == "print('v1')\n"  # осталась прежняя версия
    assert not (data / "update_state.json").exists()


def test_updater_nochange_and_unreachable_github(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    assert run_updater(code, data, "true")["status"] == "nochange"
    git(code, "remote", "set-url", "origin", "https://user:SECRETTOKEN@127.0.0.1:1/x.git")
    r = run_updater(code, data, "true")
    assert r["status"] == "failed" and "SECRETTOKEN" not in json.dumps(r)  # токен в ответ не попадает


def test_updater_rollback_restores_previous_version(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    push_version(origin, "print('v2')\n", "вторая версия")
    run_updater(code, data, "true")
    r = run_updater(code, data, "true", "--rollback")
    assert r["status"] == "rolled_back" and (code / "main.py").read_text() == "print('v1')\n"
    assert json.loads((data / "update_state.json").read_text())["status"] == "rolled_back"


def test_legacy_updater_executable_rejects_data_v2_before_switch(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    sentinel = data / "sentinel.txt"
    sentinel.write_text("unchanged")
    (data / "update_request.json").write_text(json.dumps({"platform": "max", "uid": "1"}))
    old_head = git(code, "rev-parse", "HEAD")

    (origin / "main.py").write_text("print('v2')\n")
    (origin / "compatibility.json").write_text(json.dumps({"read_versions": [1, 2], "write_version": 2}))
    git(origin, "add", "."), git(origin, "commit", "-qm", "handoff v2")

    legacy = ROOT / "tests" / "fixtures" / "updater_v1.py"
    p = subprocess.run(
        [sys.executable, str(legacy)], capture_output=True, text=True,
        env={**os.environ, "CODE_DIR": str(code), "DATA_DIR": str(data),
             "UPDATE_TEST_CMD": "true", "GITHUB_BRANCH": "main"})
    assert p.returncode == 0, p.stderr
    result = json.loads((data / "update_result.json").read_text())
    assert result["status"] == "failed"
    assert "несовместим" in result["detail"]
    assert git(code, "rev-parse", "HEAD") == old_head
    assert json.loads((code / "compatibility.json").read_text()) == {"read_versions": [1], "write_version": 1}
    assert sentinel.read_text() == "unchanged"
    assert not (data / "update_state.json").exists()


def test_updater_v2_migration_is_bound_to_executable_and_rollback(repos, tmp_path):
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    (data / "update_request.json").write_text(json.dumps({"platform": "max", "uid": "1"}))

    # Candidate writes v2. The legacy updater contract from the previous image
    # required strict bidirectional readability and therefore must reject it.
    (origin / "main.py").write_text("print('v2')\n")
    (origin / "compatibility.json").write_text(json.dumps({"read_versions": [1, 2], "write_version": 2}))
    git(origin, "add", "."), git(origin, "commit", "-qm", "handoff v2")
    old_meta = json.loads((code / "compatibility.json").read_text())
    new_meta = json.loads((origin / "compatibility.json").read_text())
    legacy_accepts = (old_meta["write_version"] in new_meta["read_versions"]
                      and new_meta["write_version"] in old_meta["read_versions"])
    assert not legacy_accepts

    # Current updater is allowed to cross the boundary because its own executable
    # contains the concrete 2 -> 1 data migration.
    result = run_updater(code, data, "true")
    assert result["status"] == "ok"
    state = json.loads((data / "update_state.json").read_text())
    assert (state["prev_data_version"], state["new_data_version"]) == (1, 2)

    db = sqlite3.connect(data / "drafts.db")
    db.execute("CREATE TABLE max_actions(id INTEGER PRIMARY KEY,state TEXT,payload TEXT)")
    db.execute("""INSERT INTO max_actions VALUES
                  (1,'handoff','{"message":{"_space":7},"_material_to_inbox":true}')""")
    db.commit()
    db.close()

    rolled = run_updater(code, data, "true", "--rollback")
    assert rolled["status"] == "rolled_back"
    assert json.loads((code / "compatibility.json").read_text()) == {"read_versions": [1], "write_version": 1}
    db = sqlite3.connect(data / "drafts.db")
    row = db.execute("SELECT state,payload FROM max_actions WHERE id=1").fetchone()
    db.close()
    assert row[0] == "pending"
    assert '"_space":7' in row[1] and '"_material_to_inbox":true' in row[1]


def test_bot_side_update_flow(repos, tmp_path, monkeypatch):
    origin, code = repos
    monkeypatch.setattr(ops, "REPO_DIR", code)
    monkeypatch.setenv("GITHUB_REPO", str(origin))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    a = admin_adapter()
    assert "последняя версия" in run(core.on_menu(a, "1", "m:upd"))[0]
    push_version(origin, "print('v2')\n", "вторая версия")
    text, rows = run(core.on_menu(a, "1", "m:upd"))
    assert "вторая версия" in text and rows[0][0][1] == "m:updgo"
    assert "только администратор" in run(core.on_menu(a, "2", "m:upd"))[0]
    assert ops.RESTART_CODE is None
    text, _ = run(core.on_menu(a, "1", "m:updgo"))
    assert "Перезапускаюсь" in text and ops.RESTART_CODE == 42
    assert json.loads((tmp_path / "data" / "update_request.json").read_text())["uid"] == "1"


def test_update_refused_while_publishing_and_when_not_configured(repos, tmp_path, monkeypatch, tg, llm, png):
    origin, code = repos
    monkeypatch.setattr(ops, "REPO_DIR", code)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    a = admin_adapter()
    assert "не настроено" in run(core.on_menu(a, "1", "m:upd"))[0]  # GITHUB_REPO не задан
    monkeypatch.setenv("GITHUB_REPO", str(origin))
    run(core.submit(tg, "9", "Анна", "Заменили масло и фильтры", png))
    core._set(draft_id(), status="publishing")
    text, _ = run(core.on_menu(a, "1", "m:updgo"))
    assert "идёт публикация" in text and ops.RESTART_CODE is None


def test_update_result_is_announced_to_requester(tmp_path, monkeypatch):
    a = admin_adapter()
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "update_result.json").write_text(json.dumps(
        {"status": "tests_failed", "platform": "tg", "uid": "1", "commit": "abc1234", "detail": "FAILED x"}))
    run(ops.announce_update_result())
    sent = a.sent("notify")
    assert sent[-1][1] == "1" and "Обновление отменено" in sent[-1][2] and "abc1234" in sent[-1][2]
    assert not (tmp_path / "update_result.json").exists()  # сообщаем один раз


def test_probation_marks_version_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "update_state.json").write_text(json.dumps({"status": "probation", "prev": "a"}))
    run(ops.probation_watch(0))
    assert json.loads((tmp_path / "update_state.json").read_text())["status"] == "ok"


def test_scrub_hides_github_token():
    assert "TOKEN" not in ops.scrub("fatal: unable to access 'https://x-access-token:TOKEN@github.com/o/r.git/'")


def test_restart_event_fires_with_code():
    async def scenario():
        waiter = asyncio.create_task(ops.wait_restart())
        await asyncio.sleep(0)
        ops.RESTART_DELAY = 0
        ops.request_restart(42)
        return await asyncio.wait_for(waiter, 2)
    assert asyncio.run(scenario()) == 42


def test_status_ignores_legacy_pause_and_shows_version(monkeypatch):
    a = admin_adapter()
    ops.set_setting("paused", "1")

    async def ok(*args, **kw):
        return "ОК"
    monkeypatch.setattr(core, "_complete", ok)
    text = run(core.status_text(a))
    assert "Бот работает" in text and "НА ПАУЗЕ" not in text and "Версия:" in text


# ---------- entrypoint.sh с подставным python ----------
@pytest.fixture
def sandbox(tmp_path):
    bin_dir, app = tmp_path / "bin", tmp_path / "app"
    bin_dir.mkdir()
    app.mkdir()
    log = tmp_path / "calls.log"
    # подставной «python»: main.py завершается кодами из файла exits (по одному на запуск), updater.py просто пишет в лог
    (bin_dir / "python").write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "-m venv" ]; then\n'
        '  mkdir -p "$4/bin" || exit 1\n'
        '  ln -sf "$0" "$4/bin/python" || exit 1\n'
        '  ln -sf "$(dirname "$0")/pip" "$4/bin/pip" || exit 1\n'
        '  exit 0\n'
        'fi\n'
        f"echo \"$@\" >> {log}\n"
        "case \"$1\" in\n"
        f"  main.py) c=$(head -n1 {tmp_path}/exits); sed -i 1d {tmp_path}/exits; exit ${{c:-0}} ;;\n"
        "esac\nexit 0\n")
    (bin_dir / "python").chmod(0o755)
    (bin_dir / "pip").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "pip").chmod(0o755)
    (app / "main.py").write_text("")
    return S(tmp=tmp_path, bin=bin_dir, app=app, log=log)


def run_entry(sb, exits, env=None):
    (sb.tmp / "exits").write_text("\n".join(map(str, exits)) + "\n")
    e = {**os.environ, "PATH": f"{sb.bin}:{os.environ['PATH']}", "APP_DIR": str(sb.app),
         "DATA_DIR": str(sb.tmp / "data"), "BOT_RUNTIME_DIR": str(sb.tmp / "runtime"), **(env or {})}
    e.pop("GITHUB_REPO", None)
    e.update(env or {})
    p = subprocess.run(["sh", str(ROOT / "entrypoint.sh")], capture_output=True, text=True, env=e, timeout=30)
    calls = sb.log.read_text().splitlines() if sb.log.exists() else []
    return p, calls


def test_entrypoint_without_github_just_runs_main(sandbox):
    p, calls = run_entry(sandbox, [0])
    assert p.returncode == 0 and calls == ["main.py"]


def test_entrypoint_update_code_runs_updater_then_restarts(sandbox):
    (sandbox.app / "code").mkdir()
    (sandbox.app / "code" / "main.py").write_text("")
    (sandbox.app / "code" / "requirements.txt").write_text("x\n")
    p, calls = run_entry(sandbox, [42, 0], {"GITHUB_REPO": "file:///x", "CODE_DIR": str(sandbox.app / "code")})
    assert p.returncode == 0
    assert calls == ["main.py", f"{sandbox.app}/updater.py", "main.py"]


def test_entrypoint_rolls_back_when_new_version_crashes_on_start(sandbox):
    code = sandbox.app / "code"
    code.mkdir()
    (code / "main.py").write_text("")
    (code / "requirements.txt").write_text("x\n")
    data = sandbox.tmp / "data"
    data.mkdir()
    (data / "update_state.json").write_text(json.dumps({"status": "probation", "prev": "abc"}))
    p, calls = run_entry(sandbox, [1, 0], {"GITHUB_REPO": "file:///x", "CODE_DIR": str(code)})
    assert calls == ["main.py", f"{sandbox.app}/updater.py --rollback", "main.py"] and p.returncode == 0


def test_entrypoint_does_not_loop_on_crash_without_update(sandbox):
    code = sandbox.app / "code"
    code.mkdir()
    (code / "main.py").write_text("")
    (code / "requirements.txt").write_text("x\n")
    p, calls = run_entry(sandbox, [3], {"GITHUB_REPO": "file:///x", "CODE_DIR": str(code)})
    assert p.returncode == 3 and calls == ["main.py"]  # обычный сбой: пусть решает Docker (restart: unless-stopped)


# ---------- main.serve: остановка ради обновления ----------
def test_serve_stops_everything_and_exits_with_code_42():
    import main
    stopped = []

    class Worker:
        name = "w"

        async def run(self):
            try:
                await asyncio.Event().wait()  # работает «вечно»
            except asyncio.CancelledError:
                stopped.append(1)
                raise

    async def scenario():
        ops.RESTART_DELAY = 0
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, ops.request_restart, 42)
        await main.serve([Worker(), Worker()])
    with pytest.raises(SystemExit) as e:
        asyncio.run(scenario())
    assert e.value.code == 42 and len(stopped) == 2  # оба мессенджера остановлены аккуратно
    ops.RESTART_DELAY = 3


def test_failed_update_names_the_failing_test_and_reason(repos, tmp_path):
    """Сообщение «обновление отменено» должно называть упавший тест, а не только «тесты не прошли»."""
    origin, code = repos
    data = tmp_path / "data"
    data.mkdir()
    (origin / "tests").mkdir()
    (origin / "tests" / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n\n\ndef test_settings_are_listed():\n"
        "    missing = ['HOUSEKEEPING_SEC']\n    assert not missing, f'нет настроек: {missing}'\n")
    git(origin, "add", "."), git(origin, "commit", "-qm", "добавили тесты")
    r = run_updater(code, data, shlex.join([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]))
    assert r["status"] == "tests_failed"
    assert "FAILED tests/test_demo.py::test_settings_are_listed" in r["detail"]
    assert "HOUSEKEEPING_SEC" in r["detail"] and "PASSED" not in r["detail"]
    assert len(r["detail"].splitlines()) <= 8  # коротко: тест и причина, без полотна вывода


def test_failed_dependency_install_preserves_original_environment_for_rollback(sandbox):
    import hashlib
    code = sandbox.app / 'code'
    code.mkdir()
    (code / 'main.py').write_text('')
    (code / 'requirements.txt').write_text('new\n')
    old = sandbox.tmp / 'old-requirements'
    old.write_text('old\n')
    old_hash = hashlib.sha256(old.read_bytes()).hexdigest()
    runtime = sandbox.tmp / "runtime"
    active = runtime / "a"
    (active / "bin").mkdir(parents=True)
    (active / "bin/python").symlink_to(sandbox.bin / "python")
    (active / "bin/pip").symlink_to(sandbox.bin / "pip")
    (active / "requirements.sha").write_text(old_hash + "\n")
    (runtime / "current").symlink_to("a")
    data = sandbox.tmp / 'data'
    data.mkdir()
    (data / 'update_state.json').write_text(json.dumps({'status': 'probation', 'prev': 'abc'}))
    python = sandbox.bin / 'python'
    script = python.read_text()
    script = script.replace('case "$1" in',
        f'case "$*" in *--rollback*) cp {shlex.quote(str(old))} {shlex.quote(str(code / "requirements.txt"))} ;; esac\ncase "$1" in')
    python.write_text(script)
    pip_log = sandbox.tmp / 'pip-calls'
    (sandbox.bin / 'pip').write_text('#!/bin/sh\n'
        f'echo "$0 $*" >> {shlex.quote(str(pip_log))}\n'
        'case "$*" in *"-r "*) exit 1 ;; esac\n')
    p, calls = run_entry(sandbox, [0], {'GITHUB_REPO': 'file:///x', 'CODE_DIR': str(code)})
    assert p.returncode == 0
    assert any('--rollback' in call for call in calls)
    installs = pip_log.read_text().splitlines()
    assert len(installs) == 2 and all(str(runtime / "b/bin/pip") in cmd for cmd in installs)
    assert not (runtime / "b/requirements.sha").exists()
    assert (runtime / "current").resolve() == active
    assert (active / "requirements.sha").read_text().strip() == old_hash
    assert calls[-1] == "main.py"
