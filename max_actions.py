"""Постоянная очередь команд MAX: до четырёх пользователей, по одной команде на пользователя."""
import asyncio
import hashlib
import json
import logging
import re
import time

import command_context
import core
import schema
import spaces

core.db.execute("""CREATE TABLE IF NOT EXISTS max_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE, uid TEXT,
    payload TEXT, state TEXT DEFAULT 'pending', created REAL DEFAULT 0,
    attempts INTEGER DEFAULT 0, next_try REAL DEFAULT 0)""")
schema.add_columns(core.db, "max_actions", ("created REAL DEFAULT 0", "attempts INTEGER DEFAULT 0", "next_try REAL DEFAULT 0", "space_id INTEGER DEFAULT 0"))
core.db.execute("UPDATE max_actions SET created=? WHERE created=0", (time.time(),))
core.db.execute("CREATE INDEX IF NOT EXISTS max_actions_pending ON max_actions(state,uid,id)")
core.db.execute("CREATE INDEX IF NOT EXISTS max_actions_handoff ON max_actions(state,space_id,id,next_try)")
core.db.execute("""CREATE TABLE IF NOT EXISTS max_handoff_failures (
    event_key TEXT PRIMARY KEY, uid TEXT, source_mid TEXT, space_id INTEGER DEFAULT 0,
    created REAL, failed_at REAL, attempts INTEGER, reason TEXT)""")
core.db.execute("""CREATE TABLE IF NOT EXISTS max_handoff_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT, kind TEXT, uid TEXT,
    space_id INTEGER DEFAULT 0, text TEXT, state TEXT DEFAULT 'pending',
    attempts INTEGER DEFAULT 0, next_try REAL DEFAULT 0, created REAL,
    last_error TEXT DEFAULT '', UNIQUE(event_key,kind,uid))""")
schema.add_columns(core.db, "max_handoff_notices", ("closed_at REAL",))
core.db.execute("CREATE INDEX IF NOT EXISTS max_handoff_failure_age ON max_handoff_failures(failed_at)")
core.db.execute("""CREATE INDEX IF NOT EXISTS max_handoff_notice_age
                   ON max_handoff_notices(state,COALESCE(closed_at,created))""")
core.db.execute("CREATE INDEX IF NOT EXISTS max_handoff_notice_due ON max_handoff_notices(state,next_try,id)")
core.db.commit()


# These buttons should be used once per rendering, even if MAX emits distinct callback IDs.
SCREEN_ACTION = re.compile(
    r"((?:w:[0-9]+:)?(?:d:(?:show|regen|len_[a-z]+|video_use|media_add|media_replace_[0-9]+):[0-9]+:[0-9]+"
    r"|m:(?:check_llm|updgo)))(?::([A-Za-z0-9_-]{8}))?"
)


def screen_action(uid, payload, mid):
    match = SCREEN_ACTION.fullmatch(payload) if isinstance(payload, str) else None
    if not match or not (match[2] or mid):
        return payload, None
    source = ("screen", match[2]) if match[2] else ("message", mid)
    identity = json.dumps((str(uid), match[1], *source), ensure_ascii=False)
    return match[1], "screen:" + hashlib.sha256(identity.encode()).hexdigest()


def enqueue(update):
    if update.get("update_type") == "message_callback":
        # Для нажатия нужен только ID исходного сообщения, а не копия поста/медиа.
        mid = ((update.get("message") or {}).get("body") or {}).get("mid")
        update = {"update_type": "message_callback", "callback": update["callback"],
                  "message": {"body": {"mid": mid}} if mid else None}
    payload = json.dumps(update, ensure_ascii=False, sort_keys=True)
    callback = update.get("callback") or {}
    message = update.get("message") or {}
    uid = str((callback.get("user") or message.get("sender") or update.get("user") or {}).get("user_id", ""))
    mid = (message.get("body") or {}).get("mid")
    identity = f"message:{uid}:{mid}" if update.get("update_type") == "message_created" and mid else payload
    _, screen_key = screen_action(uid, callback.get("payload"), mid)
    key = screen_key or callback.get("callback_id") or hashlib.sha256(identity.encode()).hexdigest()
    if update.get("_material_to_inbox"):
        import max_queue
        payload = json.dumps({**update, "_video_consent": max_queue.video_consent(message)}, ensure_ascii=False, sort_keys=True)
    core.db.execute("INSERT OR IGNORE INTO max_actions(event_key,uid,payload,created) VALUES(?,?,?,?)", (key, uid, payload, time.time()))
    core.db.commit()


def recover():
    """Recover ordered commands and independent handoffs without re-routing frozen materials."""
    core.db.execute("UPDATE max_actions SET state='pending' WHERE state='processing'")
    core.db.execute("UPDATE max_actions SET state='handoff' WHERE state='handoff_processing'")
    core.db.execute("""UPDATE max_handoff_notices
                       SET state='unknown',closed_at=unixepoch(),last_error='Процесс остановился во время отправки; результат неизвестен'
                       WHERE state='sending'""")
    core.db.commit()


def stage_notice(db, event_key, kind, uid, sid, text, now=None):
    now = time.time() if now is None else now
    db.execute("""INSERT OR IGNORE INTO max_handoff_notices
                  (event_key,kind,uid,space_id,text,created)
                  VALUES(?,?,?,?,?,?)""",
               (event_key, kind, str(uid or ""), int(sid or 0), text[:500], now))


def material_failure_recipients(adapter, sid):
    """Resolve notice recipients before the terminal SQLite transaction starts."""
    try:
        with spaces.enter(spaces.get(sid) if spaces.INSTALLED and sid else None):
            return "staff", list(core.staff(core.ADAPTERS["max"]))
    except Exception:
        logging.getLogger("max_actions").warning(
            "не удалось определить администраторов для terminal material space=%s", sid, exc_info=True)
        root = spaces.root().adapters["max"] if spaces.INSTALLED else adapter
        return "global_staff", list(getattr(root, "global_admins", core._base_admins(root)))


def stage_material_failure(event_key, uid, source_mid, sid, created, attempts, reason,
                           user_text=None, staff_text=None, staff_kind=None, staff_uids=(),
                           now=None, db=None):
    """Stage only SQLite writes; caller resolves recipients and commits with the terminal state change."""
    now = time.time() if now is None else now
    db = db or spaces.queue_db()
    safe_reason = (reason or "Материал не обработан")[:240]
    db.execute("""INSERT OR REPLACE INTO max_handoff_failures
                  (event_key,uid,source_mid,space_id,created,failed_at,attempts,reason)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (event_key, str(uid or ""), str(source_mid or ""), int(sid or 0),
                created, now, int(attempts or 0), safe_reason))
    if user_text and uid:
        stage_notice(db, event_key, "user", uid, sid, user_text, now)
    if staff_text and staff_kind:
        for admin_uid in staff_uids:
            stage_notice(db, event_key, staff_kind, admin_uid, sid, staff_text, now)


class Worker:
    name = "max_actions"

    def __init__(self, adapter):
        self.adapter = adapter
        self.active = {}
        self.handoffs = {}
        self.notices = {}
        self.clean_task = None
        self.clean_requested = True
        self.last_cleanup = 0.0

    def finished(self, task):
        self.clean_requested = True
        if not task.cancelled():
            task.exception()

    async def process(self, row):
        material_transfer = False
        try:
            update = json.loads(row["payload"])
            material_transfer = bool(update.pop("_material_to_inbox", False))
            route_now = bool(update.pop("_route_on_process", False))
            if route_now:
                update = spaces.stamp(update)
            if material_transfer:
                # Ordered phase ends here. Persist the selected workspace and remove
                # the routing flag atomically with state='handoff'. From this commit
                # onward later commands of the same user may proceed independently.
                message = update.get("message") or {}
                space_id = int(message.get("_space") or 0)
                payload = json.dumps({**update, "_material_to_inbox": True},
                                     ensure_ascii=False, sort_keys=True)
                core.db.execute("""UPDATE max_actions
                                   SET payload=?,state='handoff',space_id=?,attempts=0,next_try=0
                                   WHERE id=? AND state='processing'""",
                                (payload, space_id, row["id"]))
                core.db.commit()
                return
            token = command_context.EVENT.set(row["event_key"])
            try:
                await self.adapter.handle(update)
            finally:
                command_context.EVENT.reset(token)
        except asyncio.CancelledError:
            core.db.execute("UPDATE max_actions SET state='pending' WHERE id=? AND state='processing'", (row["id"],))
            core.db.commit()
            raise
        except Exception as exc:
            if material_transfer:
                # Workspace is not frozen yet, so ordering must remain blocked until
                # routing succeeds. This phase has no external side effect for media
                # and is safe to retry with backoff without losing the payload.
                now = time.time()
                attempt = int(row["attempts"] or 0) + 1
                if now - float(row["created"] or now) >= 7 * 86400:
                    self._terminal_handoff(row, update if 'update' in locals() else {}, attempt, now, core.err(exc))
                    return
                delay = min(30 * 2 ** min(attempt - 1, 7), 3600)
                core.db.execute("""UPDATE max_actions SET state='pending',attempts=?,next_try=?
                                   WHERE id=?""", (attempt, now + delay, row["id"]))
                core.db.commit()
                logging.getLogger("max_actions").exception(
                    "не удалось определить workspace материала %s; повтор через %.0f с", row["id"], delay)
                return
            # Unknown side effects of ordinary commands are never replayed automatically.
            core.db.execute("UPDATE max_actions SET state='failed',payload='' WHERE id=?", (row["id"],))
            core.db.commit()
            logging.getLogger("max_actions").exception("ошибка фоновой команды %s", row["id"])
            try:
                await self.adapter.notify(row["uid"], "⚠️ Не удалось выполнить действие. Проверьте результат и повторите его при необходимости.")
            except Exception:
                logging.getLogger("max_actions").warning("не удалось сообщить об ошибке команды")
        else:
            core.db.execute("UPDATE max_actions SET state='done',payload='' WHERE id=?", (row["id"],))
            core.db.commit()

    async def process_handoff(self, row):
        try:
            update = json.loads(row["payload"])
            update.pop("_material_to_inbox", None)
            # Старые события без снимка настроек не дают согласия на авторазбор.
            update.setdefault("_video_consent", "")
            import max_queue
            max_queue.enqueue(update)
        except asyncio.CancelledError:
            core.db.execute("UPDATE max_actions SET state='handoff' WHERE id=? AND state='handoff_processing'", (row["id"],))
            core.db.commit()
            raise
        except Exception as exc:
            now = time.time()
            attempt = int(row["attempts"] or 0) + 1
            created = float(row["created"] or now)
            if now - created >= 7 * 86400:
                self._terminal_handoff(row, update if 'update' in locals() else {}, attempt, now, core.err(exc))
                return
            delay = min(30 * 2 ** min(attempt - 1, 7), 3600)
            core.db.execute("""UPDATE max_actions SET state='handoff',attempts=?,next_try=?
                               WHERE id=? AND state='handoff_processing'""",
                            (attempt, now + delay, row["id"]))
            core.db.commit()
            logging.getLogger("max_actions").exception(
                "handoff материала %s не удался; повтор через %.0f с", row["id"], delay)
            return
        core.db.execute("UPDATE max_actions SET state='done',payload='',next_try=0 WHERE id=? AND state='handoff_processing'",
                        (row["id"],))
        core.db.commit()

    def _terminal_handoff(self, row, update, attempt, now, reason):
        message = update.get("message") or {}
        mid = ((message.get("body") or {}).get("mid") or "")
        sid = int(row["space_id"] or message.get("_space") or 0)
        staff_kind, staff_uids = material_failure_recipients(self.adapter, sid)
        db = spaces.queue_db()
        try:
            stage_material_failure(
                row["event_key"], row["uid"], mid, sid, row["created"], attempt, reason,
                user_text="⚠️ Материал не удалось поставить в очередь обработки. Отправьте его заново.",
                staff_text=(f"⚠️ Материал пользователя {row['uid']} не удалось передать в очередь за 7 дней. "
                            f"mid={mid or 'неизвестен'}, попыток={attempt}. Попросите отправить материал заново."),
                staff_kind=staff_kind, staff_uids=staff_uids, now=now, db=db)
            db.execute("""UPDATE max_actions SET state='failed',payload='',attempts=?,next_try=0,space_id=?
                          WHERE id=?""", (attempt, sid, row["id"]))
            db.commit()
        except Exception:
            db.rollback()
            raise
        logging.getLogger("max_actions").error("terminal handoff failure event=%s space=%s", row["event_key"][:8], sid)

    async def process_notice(self, row):
        # Resolve workspace/recipient before the send boundary. Any failure here is
        # definitely pre-send and therefore safe to retry with backoff.
        try:
            if row["kind"] == "global_staff":
                space = None
                adapter = spaces.root().adapters["max"] if spaces.INSTALLED else self.adapter
                allowed = spaces.global_admin(row["uid"]) if spaces.INSTALLED else str(row["uid"]) in core.staff(adapter)
                if not allowed:
                    self._skip_notice(row, "Права глобального администратора отозваны")
                    return
            else:
                space = spaces.get(row["space_id"]) if spaces.INSTALLED and row["space_id"] else None
                with spaces.enter(space):
                    adapter = core.ADAPTERS["max"]
                    if row["kind"] == "staff" and str(row["uid"]) not in core.staff(adapter):
                        self._skip_notice(row, "Права администратора пространства отозваны")
                        return
        except Exception as exc:
            self._notice_prepare_failed(row, exc)
            return

        # From this point the adapter call may reach MAX. Ambiguous send failures must
        # not be retried automatically because that could duplicate the warning.
        try:
            with spaces.enter(space):
                await adapter.notify(row["uid"], row["text"])
        except asyncio.CancelledError:
            core.db.execute("""UPDATE max_handoff_notices
                               SET state='unknown',closed_at=unixepoch(),last_error='Отправка прервана; результат неизвестен'
                               WHERE id=? AND state='sending'""", (row["id"],))
            core.db.commit()
            raise
        except Exception as exc:
            self._notice_failed(row, exc)
            return
        core.db.execute("UPDATE max_handoff_notices SET state='done',closed_at=unixepoch(),last_error='' WHERE id=? AND state='sending'", (row["id"],))
        core.db.commit()

    def _notice_prepare_failed(self, row, exc):
        attempts = int(row["attempts"] or 0) + 1
        delay = min(30 * 2 ** min(attempts - 1, 7), 3600)
        db = spaces.queue_db()
        db.execute("""UPDATE max_handoff_notices
                      SET state='pending',attempts=?,next_try=?,last_error=?
                      WHERE id=? AND state='sending'""",
                   (attempts, time.time() + delay, core.err(exc)[:240], row["id"]))
        db.commit()

    def _skip_notice(self, row, reason):
        db = spaces.queue_db()
        db.execute("""UPDATE max_handoff_notices
                      SET state='skipped',closed_at=unixepoch(),next_try=0,last_error=?
                      WHERE id=? AND state='sending'""", (reason[:240], row["id"]))
        db.commit()

    def _notice_failed(self, row, exc):
        import httpx
        attempts = int(row["attempts"] or 0) + 1
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        safe_network = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
        if status == 429 or safe_network:
            state, delay = "pending", min(30 * 2 ** min(attempts - 1, 7), 3600)
        elif status is not None and 400 <= status < 500 and status != 408:
            state, delay = "failed", 0
        else:
            # The request may have reached MAX (408/5xx/read-write failure). Do not
            # automatically retry an ambiguous notification and risk duplicates.
            state, delay = "unknown", 0
        core.db.execute("""UPDATE max_handoff_notices SET state=?,attempts=?,next_try=?,last_error=?,closed_at=?
                           WHERE id=?""",
                        (state, attempts, time.time() + delay if delay else 0, core.err(exc)[:240],
                         None if delay else time.time(), row["id"]))
        core.db.commit()

    def schedule(self):
        self.active = {uid: task for uid, task in self.active.items() if not task.done()}
        now = time.time()
        rows = core.db.execute("""SELECT a.* FROM max_actions a JOIN (
            SELECT MIN(id) AS id FROM max_actions WHERE state='pending' GROUP BY uid
            ) first ON first.id=a.id
            WHERE a.next_try<=? ORDER BY a.id LIMIT 8""", (now,)).fetchall()
        for row in rows:
            if len(self.active) >= 4 or core.SHUTTING_DOWN:
                break
            if row["uid"] in self.active:
                continue
            changed = core.db.execute("UPDATE max_actions SET state='processing' WHERE id=? AND state='pending'", (row["id"],)).rowcount
            core.db.commit()
            if not changed:
                continue
            self.active[row["uid"]] = asyncio.create_task(core._guard(self.process(dict(row))))
            self.active[row["uid"]].add_done_callback(self.finished)

    def schedule_handoffs(self):
        self.handoffs = {rid: task for rid, task in self.handoffs.items() if not task.done()}
        slots = max(0, 2 - len(self.handoffs))
        if not slots or core.SHUTTING_DOWN:
            return
        now = time.time()
        rows = core.db.execute("""SELECT a.* FROM max_actions a JOIN (
            SELECT MIN(id) AS id FROM max_actions
            WHERE state IN ('handoff','handoff_processing') GROUP BY space_id
            ) first ON first.id=a.id
            WHERE a.state='handoff' AND a.next_try<=?
            ORDER BY a.id LIMIT ?""", (now, slots)).fetchall()
        for row in rows:
            changed = core.db.execute("""UPDATE max_actions SET state='handoff_processing'
                                         WHERE id=? AND state='handoff'""", (row["id"],)).rowcount
            core.db.commit()
            if not changed:
                continue
            task = asyncio.create_task(core._guard(self.process_handoff(dict(row))))
            self.handoffs[row["id"]] = task
            task.add_done_callback(self.finished)

    def schedule_notices(self):
        self.notices = {nid: task for nid, task in self.notices.items() if not task.done()}
        slots = max(0, 2 - len(self.notices))
        if not slots or core.SHUTTING_DOWN:
            return
        rows = core.db.execute("""SELECT * FROM max_handoff_notices
                                  WHERE state='pending' AND next_try<=?
                                  ORDER BY id LIMIT ?""", (time.time(), slots)).fetchall()
        for row in rows:
            changed = core.db.execute("""UPDATE max_handoff_notices SET state='sending'
                                         WHERE id=? AND state='pending'""", (row["id"],)).rowcount
            core.db.commit()
            if not changed:
                continue
            task = asyncio.create_task(core._guard(self.process_notice(dict(row))))
            self.notices[row["id"]] = task
            task.add_done_callback(self.finished)

    async def run(self):
        recover()
        while not core.SHUTTING_DOWN:
            self.schedule()
            self.schedule_handoffs()
            self.schedule_notices()
            if (self.clean_requested or time.monotonic() - self.last_cleanup >= 30) and (self.clean_task is None or self.clean_task.done()):
                self.clean_requested = False
                self.last_cleanup = time.monotonic()
                self.clean_task = asyncio.create_task(core._guard(self.adapter.cleanup_stale_buttons()))
                self.clean_task.add_done_callback(lambda t: t.cancelled() or t.exception())
            await asyncio.sleep(1)
