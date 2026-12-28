"""Permanent deletion of a single additional workspace after admin confirmation."""
import asyncio
import logging
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import spaces

log = logging.getLogger(__name__)
_PREFIX = "workspace_purge:"
_cleaning: set[int] = set()
_BUSY = ("Завершите обработку материалов и публикации, разберите черновики на проверке "
         "и ошибки очереди перед удалением.")


def _folder(sid: int) -> tuple[Path, str]:
    """Derive the path from the registry ID only. Never accept a stored path."""
    if type(sid) is not int or sid <= 0:
        raise ValueError("Недопустимый номер пространства")
    base = spaces.root().folder.resolve(strict=True)
    parent = base / "spaces"
    folder = parent / str(sid)
    for path in (parent, folder):
        if path.is_symlink() or path.resolve() != path or path.is_mount():
            raise ValueError("Нестандартный каталог пространства")
    try:
        info = folder.stat()
    except FileNotFoundError:
        return folder, ""
    if not folder.is_dir() or not info.st_ino:
        raise ValueError("Не удалось проверить каталог пространства")
    return folder, f"{info.st_dev}:{info.st_ino}"


def _draft_blocker(db):
    if db.execute("""SELECT 1 FROM drafts WHERE status IS NULL OR
                     status NOT IN ('published','deleted','expired') LIMIT 1""").fetchone():
        return _BUSY
    if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='max_draft_ui'").fetchone()
            and db.execute("SELECT 1 FROM max_draft_ui u JOIN drafts d ON d.id=u.did LIMIT 1").fetchone()):
        return "Бот ещё убирает закрытые карточки из чата. Повторите удаление после очистки."
    return None


def _blocker(sid, space, folder):
    db = spaces.root().db
    if (spaces.ACTIVE[sid] or spaces.queue_busy(sid)
            or db.execute("SELECT 1 FROM max_inbox WHERE space_id=? AND state='failed' LIMIT 1", (sid,)).fetchone()
            or db.execute("""SELECT 1 FROM max_handoff_notices WHERE space_id=?
                             AND state IN ('pending','sending') LIMIT 1""", (sid,)).fetchone()):
        return _BUSY
    if space:
        return _draft_blocker(space.db)
    # Old archives and failed setups are not running. Never initialise a bot to inspect them.
    database = folder / "drafts.db"
    if database.is_symlink():
        raise ValueError("Нестандартный файл базы")
    if database.exists():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as stored:
            return _draft_blocker(stored)
    return None


def _forget(sid, archived, identity):
    db = spaces.root().db
    try:
        table = "archived_workspaces" if archived else "workspaces"
        if db.execute(f"DELETE FROM {table} WHERE id=?", (sid,)).rowcount != 1:
            raise ValueError("Пространство уже изменилось")
        db.execute("DELETE FROM workspace_routes WHERE sid=?", (sid,))
        db.execute("DELETE FROM dialog_state WHERE kind='channel_report'")
        # Keep a non-matching choice so the next upload cannot silently go to another team.
        db.execute("UPDATE prefs SET value='' WHERE platform='max' AND key='submission_team' AND value=?", (str(sid),))
        db.execute("DELETE FROM max_handoff_failures WHERE space_id=?", (sid,))
        db.execute("DELETE FROM max_handoff_notices WHERE space_id=?", (sid,))
        # Keep event keys until the normal deduplication window expires.
        db.execute("UPDATE max_actions SET uid='',payload='' WHERE space_id=? AND state IN ('done','failed')", (sid,))
        db.execute("""UPDATE max_inbox SET payload='',error='',generation=''
                      WHERE space_id=? AND state IN ('done','expired','quarantined')""", (sid,))
        if identity:
            db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (_PREFIX + str(sid), identity))
        db.commit()
    except BaseException:
        db.rollback()
        raise


async def _purge(sid, identity):
    if sid in _cleaning or sid in spaces.OPEN or spaces.settings_record(sid) or spaces.archived_record(sid):
        return False
    _cleaning.add(sid)
    try:
        folder, current = _folder(sid)
        if current:
            if current != identity:
                raise ValueError("Каталог пространства заменён")
            await asyncio.to_thread(shutil.rmtree, folder)
        db = spaces.root().db
        try:
            db.execute("DELETE FROM settings WHERE key=? AND value=?", (_PREFIX + str(sid), identity))
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise
        return True
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        log.warning("Не завершена очистка пространства №%s (%s)", sid, type(exc).__name__)
        return False
    finally:
        _cleaning.discard(sid)


async def retry_pending():
    """The registry removal and cleanup marker were committed in one transaction."""
    rows = spaces.root().db.execute("SELECT key,value FROM settings WHERE key GLOB ?", (_PREFIX + "*",)).fetchall()
    for row in rows:
        value = row["key"][len(_PREFIX):]
        if value.isascii() and value.isdigit() and len(value) <= 9 and not value.startswith("0"):
            await _purge(int(value), row["value"])


async def apply(saved):
    sid = saved["sid"]
    archived = saved["action"] == "space_delete_archived"
    if type(sid) is not int or sid <= 0 or saved.get("expires", 0) <= time.time():
        return "Подтверждение устарело. Откройте пространство заново.", None
    if spaces.update_in_progress():
        return "Обновление ещё проверяется. Повторите удаление через пару минут.", None
    row = spaces.archived_record(sid) if archived else spaces.settings_record(sid)
    other = spaces.settings_record(sid) if archived else spaces.archived_record(sid)
    space = spaces.OPEN.get(sid)
    if not row or other or (archived and space) or spaces.settings_values(row) != saved["before"]:
        return "Пространство уже изменилось. Откройте список заново.", None
    # No await between validating the current record, committing and removing the runtime.
    try:
        folder, identity = _folder(sid)
        if reason := _blocker(sid, space, folder):
            return reason, None
        _forget(sid, archived, identity)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        log.warning("Удаление пространства №%s отменено (%s)", sid, type(exc).__name__)
        return "Удаление отменено. Проверьте базу и каталог пространства.", None
    spaces.OPEN.pop(sid, None)
    spaces.WAITING_MEMBER.difference_update({key for key in spaces.WAITING_MEMBER if key[0] == sid})
    spaces.clear_workspace_confirmations(sid)
    if space:
        await spaces.close_space(space)
    done = not identity or await _purge(sid, identity)
    result = (f"Пространство «{row['name']}» №{sid} удалено." if done else
              f"Пространство №{sid} отключено. Файлы ещё не удалены. Бот повторит очистку автоматически.")
    text, rows = spaces.view()
    return result + "\n\n" + text, rows
