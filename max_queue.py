"""Очередь материалов: ограниченный параллелизм между пространствами, порядок внутри каждого."""
import asyncio
import hashlib
import json
import logging
import shutil
import time

import core
import spaces

log = logging.getLogger("max_queue")
QUARANTINE_RETENTION_SEC = 30 * 86400
ERRORS_PER_PAGE = 5
CLEANUP_BATCH = 32


def cache_dir(key, space_id=None):
    base = core.DATA
    if spaces.INSTALLED and space_id is not None:
        base = spaces.root().folder
        if space_id:
            base = base / "spaces" / str(int(space_id))
    return base / "inbox" / hashlib.sha256(key.encode()).hexdigest()


async def download(adapter, attachment, limit, kind, key, index):
    if not key:
        return await adapter._download(attachment, limit, kind)
    folder = cache_dir(key)
    path = folder / str(index)
    if path.exists():
        if path.stat().st_size > limit:
            raise core.BadImage("Превышен допустимый размер материала")
        return await asyncio.to_thread(path.read_bytes)
    data = await adapter._download(attachment, limit, kind)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f"{index}.part"
    await asyncio.to_thread(temp.write_bytes, data)
    temp.replace(path)
    return data


def clear_cache(key, space_id=None):
    folder = cache_dir(key, space_id)
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        # A concurrent cleanup may already have removed the whole directory.
        if folder.exists():
            raise


def _clean_terminal_cache(key, sid, now):
    try:
        clear_cache(key, sid)
    except OSError:
        log.warning("Не удалось очистить кэш %s, повтор через 5 минут", key[:8], exc_info=True)
        retry_at = now + 300
    else:
        retry_at = None
    core.db.execute("""UPDATE max_inbox SET cache_retry_at=?,payload='',generation=''
                       WHERE event_key=? AND state IN ('done','expired','quarantined')""", (retry_at, key))
    core.db.commit()


def clean_due_cache(now):
    # Includes legacy quarantine records whose payload was scrubbed before the files.
    rows = core.db.execute(
        """SELECT event_key,space_id FROM max_inbox WHERE cache_retry_at<=?
           AND (state IN ('done','expired') OR (state='quarantined' AND created<?))
           LIMIT ?""", (now, now - QUARANTINE_RETENTION_SEC, CLEANUP_BATCH)).fetchall()
    for row in rows:
        _clean_terminal_cache(row["event_key"], row["space_id"], now)


def is_material(update):
    message = update.get("message") or {}
    body = message.get("body") or {}
    return (update.get("update_type") == "message_created"
            and (message.get("recipient") or {}).get("chat_type", "dialog") == "dialog"
            and any(a.get("type") in ("image", "video")
                    for a in (body.get("attachments") or [])))


def video_consent(message):
    from services import video_analysis
    attachments = (message.get("body") or {}).get("attachments") or []
    return video_analysis.auto_version() if any(a.get("type") == "video" for a in attachments) else ""


def enqueue(update):
    message = dict(update["message"])
    spaces.resolve_legacy_submission(message)
    event = {**update, "message": message}
    consent = event.pop("_video_consent", None)
    mid = (message.get("body") or {}).get("mid")
    identity = (f"{(message.get('sender') or {}).get('user_id')}:{mid}" if mid
                else json.dumps(event, ensure_ascii=False, sort_keys=True))
    key = hashlib.sha256(identity.encode()).hexdigest()
    message["_video_consent"] = video_consent(message) if consent is None else consent
    payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
    core.db.execute("INSERT OR IGNORE INTO max_inbox(event_key,payload,created,space_id) VALUES(?,?,?,?)",
                    (key, payload, time.time(), message.get("_space", 0)))
    core.db.commit()  # только после этой записи polling может подтвердить marker
    return key


def recover():
    core.db.execute("UPDATE max_inbox SET state='pending' WHERE state='processing'")
    core.db.commit()


def retry(key, version, *, all_spaces):
    """Каждая кнопка относится к одному сбою. Два администратора не могут повторить его дважды."""
    queue = spaces.queue_db()
    sql = """UPDATE max_inbox SET state='pending',attempts=0,next_try=0,retry_version=retry_version+1,
             generation=CASE WHEN generation='sending' THEN '' ELSE generation END
             WHERE event_key=? AND state='failed' AND retry_version=?"""
    params = [key, version]
    if spaces.active_id() or not all_spaces:
        sql += " AND space_id=?"
        params.append(spaces.active_id())
    try:
        changed = queue.execute(sql, params).rowcount
        queue.commit()
        return bool(changed)
    except Exception:
        queue.rollback()
        raise


def view(all_spaces=None, page=0):
    queue = spaces.queue_db()
    limited = bool(spaces.active_id()) or all_spaces is False
    clause = " WHERE space_id=?" if limited else ""
    args = (spaces.active_id(),) if limited else ()
    counts = dict(queue.execute("SELECT state,COUNT(*) FROM max_inbox" + clause + " GROUP BY state", args).fetchall())
    text = "Обработка материалов"
    if not any(counts.get(k) for k in ("pending", "processing", "failed", "quarantined")):
        text += "\nОчередь пуста. Ошибок нет."
    else:
        text += (f"\nВ очереди — {counts.get('pending', 0)}\nВ работе — {counts.get('processing', 0)}"
                 f"\nС ошибкой — {counts.get('failed', 0)}")
        if counts.get("quarantined"):
            text += f"\nВ карантине — {counts['quarantined']}. Нужна ручная проверка."
    rows = []
    pages = max(1, (counts.get("failed", 0) + ERRORS_PER_PAGE - 1) // ERRORS_PER_PAGE)
    page = min(max(0, page), pages - 1)
    if pages > 1:
        text += f"\nОшибки · страница {page + 1} из {pages}."
    condition = " AND space_id=?" if args else ""
    query = ("SELECT event_key,error,space_id,retry_version FROM max_inbox WHERE state='failed'" + condition
             + " ORDER BY created,event_key LIMIT ? OFFSET ?")
    for row in queue.execute(query, (*args, ERRORS_PER_PAGE, page * ERRORS_PER_PAGE)):
        key = row["event_key"]
        team = ""
        if spaces.INSTALLED and not limited:
            sid = row["space_id"]
            record = spaces.settings_record(sid) if sid else None
            name = record["name"] if sid and record else spaces.root().name if not sid else f"Команда №{sid}"
            team = " ".join(name.split())[:40] + " · "
        text += f"\n• {team}{key[:8]}: {row['error'][:120]}"
        version = row["retry_version"]
        suffix = f":{version}:{page}" if version or page else ""
        rows.append([(f"🔁 Повторить {team}{key[:8]}", f"m:inretry:{key}{suffix}")])
    if rows:
        text += "\n\nПовтор может быть платным. Если результат неизвестен, сначала проверьте расходы."
    nav = []
    if page:
        nav.append(("← Назад", f"m:inbox:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Далее →", f"m:inbox:{page + 1}"))
    if nav:
        rows.append(nav)
    return text, rows


class Worker:
    name = "max_queue"

    def __init__(self, adapter):
        self.adapter = adapter

    def _terminal(self, row, now, attempts, *, message=None, error=None):
        """Persist the failure, notices and terminal state in a single transaction."""
        import max_actions
        key = row["event_key"]
        sid = int(row["space_id"] or (message or {}).get("_space") or 0)
        uid = mid = ""
        user_text = None
        if error is not None:
            state = "quarantined"
            reason = ("Повреждён payload max_inbox: " + core.err(error))[:240]
            staff_text = (f"⚠️ Материал {key[:8]} помещён в карантин: "
                          "повреждены сохранённые данные. Требуется административный разбор.")
        else:
            state = "expired"
            uid = str((message.get("sender") or {}).get("user_id") or "")
            mid = str((message.get("body") or {}).get("mid") or "")
            reason = "Истёк семидневный срок обработки в max_inbox"
            if uid:
                user_text = "⚠️ Материал не удалось обработать за 7 дней. Отправьте его заново."
            who = f" пользователя {uid}" if uid else ""
            staff_text = f"⚠️ Истёк срок обработки материала {key[:8]}{who}. Попросите отправить материал заново."
        staff_kind, staff_uids = max_actions.material_failure_recipients(self.adapter, sid)
        db = spaces.queue_db()
        try:
            changed = db.execute(
                """UPDATE max_inbox SET state=?,space_id=?,generation='',next_try=0,error=?,
                   payload=CASE WHEN ?='expired' THEN '' ELSE payload END
                   WHERE event_key=? AND state=?""", (state, sid, reason, state, key, row["state"])).rowcount
            if changed:
                max_actions.stage_material_failure(
                    key, uid, mid, sid, row["created"], attempts, reason, user_text=user_text,
                    staff_text=staff_text, staff_kind=staff_kind, staff_uids=staff_uids, now=now, db=db)
            db.commit()
        except Exception:
            db.rollback()
            raise
        if changed and state == "expired":
            _clean_terminal_cache(key, sid, now)

    @staticmethod
    def _payload(row):
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict) or not isinstance(payload.get("message"), dict):
            raise ValueError("payload не содержит объект message")
        return payload

    def _expire(self, now):
        rows = core.db.execute(
            """SELECT * FROM max_inbox WHERE state IN ('pending','failed') AND created<?
               ORDER BY created LIMIT ?""", (now - 7 * 86400, CLEANUP_BATCH)).fetchall()
        for row in rows:
            try:
                message = self._payload(row)["message"]
            except (TypeError, ValueError) as exc:
                self._terminal(row, now, row["attempts"], error=exc)
            else:
                self._terminal(row, now, row["attempts"], message=message)

    async def process_once(self, now=None):
        now = time.time() if now is None else now
        clean_due_cache(now)
        self._expire(now)
        if core.SHUTTING_DOWN:
            return False
        row = core.db.execute("SELECT a.* FROM max_inbox a WHERE a.state='pending' AND a.next_try<=? AND (a.created IS NULL OR a.created>=?) "
                              "AND NOT EXISTS (SELECT 1 FROM max_inbox busy WHERE busy.space_id=a.space_id AND busy.state='processing') "
                              "ORDER BY a.created LIMIT 1",
                              (now, now - 7 * 86400)).fetchone()
        if not row:
            return False
        key, attempt = row["event_key"], row["attempts"] + 1
        changed = core.db.execute("UPDATE max_inbox SET state='processing',attempts=? WHERE event_key=? AND state='pending'",
                                  (attempt, key)).rowcount
        core.db.commit()
        if not changed:
            return False
        try:
            try:
                payload = self._payload(row)
            except (TypeError, ValueError) as exc:
                self._terminal({**row, "state": "processing"}, now, attempt, error=exc)
                return True
            message = payload["message"]
            if spaces.INSTALLED and message.get("_team_choice_required"):
                spaces.resolve_legacy_submission(message)
                core.db.execute("""UPDATE max_inbox SET state='pending',attempts=?,space_id=?,payload=?
                                   WHERE event_key=? AND state='processing'""",
                                (row["attempts"], message["_space"], json.dumps(payload, ensure_ascii=False), key))
                core.db.commit()
                return True
            if spaces.INSTALLED:
                message = {"_space": row["space_id"], **message}
            await self.adapter.on_message(message, source_key=key)
        except asyncio.CancelledError:
            core.db.execute("UPDATE max_inbox SET state='pending' WHERE event_key=? AND state='processing'", (key,))
            core.db.commit()
            raise
        except core.RateLimited:
            core.db.execute("UPDATE max_inbox SET state='pending',attempts=?,next_try=?,error=? WHERE event_key=? AND state='processing'",
                            (row["attempts"], now + 3600, "Лимит материалов: повтор через час", key))
            core.db.commit()
        except Exception as exc:
            await self._failed(row, key, attempt, now, exc)
        else:
            core.db.execute("UPDATE max_inbox SET state='done',payload='',generation='',error='' WHERE event_key=?", (key,))
            core.db.commit()
            _clean_terminal_cache(key, row["space_id"], now)
        return True

    async def _failed(self, row, key, attempt, now, exc):
        incomplete = isinstance(exc, core.IncompleteGeneration)
        ambiguous = isinstance(exc, core.AmbiguousGeneration)
        permanent = isinstance(exc, core.PermanentGeneration)
        manual = incomplete or ambiguous or permanent
        state = "failed" if manual or attempt >= 8 else "pending"
        changed = core.db.execute("UPDATE max_inbox SET state=?,next_try=?,error=? WHERE event_key=? AND state='processing'",
                                  (state, now + min(30 * 2 ** min(attempt - 1, 7), 3600), core.err(exc)[:300], key)).rowcount
        core.db.commit()
        if not changed:
            return  # пост уже полностью опубликован; очищенную очередь не оживляем
        log.warning("материал %s: попытка %s не удалась: %s", key[:8], attempt, core.err(exc))
        if state == "failed":
            reason = ("⚠️ Результат запроса к нейросети неизвестен; автоматический платный повтор остановлен.\n" if ambiguous else
                      "⚠️ Нейросеть отклонила запрос; автоматические повторы остановлены.\n" if permanent else
                      "⚠️ Нет готового текста. Автоматические платные повторы остановлены.\n" if incomplete else
                      "⚠️ Материал не обработан после 8 попыток.\n")
            if spaces.INSTALLED and row["space_id"]:
                with spaces.enter(spaces.get(row["space_id"])):
                    text, rows = view()
                    await core._tell_admins(core.ADAPTERS["max"], reason + text, rows)
            else:
                text, rows = view()
                if self.adapter.admins:
                    await core._tell_admins(self.adapter, reason + text, rows)
                else:
                    await core.alert_staff(self.adapter, reason + text)

    async def run(self):
        recover()  # также после перезапуска фоновой задачи супервизором
        count = max(1, min(2, int(core.env("MATERIAL_WORKERS", "2"))))
        tasks = [asyncio.create_task(self.run_lane()) for _ in range(count)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_lane(self):
        while not core.SHUTTING_DOWN:
            if not await core._guard(self.process_once()):
                await asyncio.sleep(2)
