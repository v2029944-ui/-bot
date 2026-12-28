"""MAX-адаптер на прямых запросах к официальному Bot API (https://dev.max.ru/docs-api)."""
import asyncio
import contextvars
import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

import comparison
import configuration
import core
import dialog_state
import healthcheck
import max_actions
import max_queue
import max_tls
import post_footer
import spaces
from services import channels, contacts, publication, review_media, storage, unassigned, video_analysis
from services.people import REVIEW_ALL_BUTTON

log = logging.getLogger("max")
API = "https://platform-api2.max.ru"
REVIEW_CLEANUP_BATCH = 20
REVIEW_CLEANUP_TIMEOUT = 10
REVIEW_CLEANUP_BUDGET = 15
REVIEW_CLEANUP_ATTEMPTS = 5
UPLOAD_CACHE_LIMIT = 256


class MaxOperationRejected(RuntimeError):
    """MAX explicitly rejected an operation in a successful HTTP response."""


class _RateGate:
    """Simple sliding-window limiter for documented MAX API request caps."""

    def __init__(self, limit: int, period: float = 1.0, *, shared=None):
        self.limit, self.period = limit, period
        self._times: list[float] = []
        self._shared = shared
        self._waiting = 0

    def idle(self, now):
        return not self._waiting and (not self._times or now - self._times[-1] >= self.period)

    def _delay(self, now):
        self._times = [t for t in self._times if now - t < self.period]
        return self.period - (now - self._times[0]) if len(self._times) >= self.limit else 0.0

    async def wait(self):
        # Registry is local to one event loop. Check and reserve both windows
        # without yielding, then recheck both after any wait.
        gates = (self, self._shared) if self._shared else (self,)
        while True:
            now = time.monotonic()
            delay = max(gate._delay(now) for gate in gates)
            if delay <= 0:
                for gate in gates:
                    gate._times.append(now)
                return
            self._waiting += 1
            try:
                await asyncio.sleep(max(0.001, delay))
            finally:
                self._waiting -= 1


class _RateRegistry:
    def __init__(self):
        self.api = _RateGate(30)
        self.answers: dict[str, _RateGate] = {}
        self.message_mutation = _RateGate(2, shared=self.api)
        self.messages: dict[str, _RateGate] = {}
        self._sweep_at = time.monotonic() + self.api.period

    def prune(self):
        # No await between looking up a gate and entering wait(). Sleeping callers
        # still own their gate, even when all previous reservations have expired.
        now = time.monotonic()
        if now >= self._sweep_at:
            for group in (self.messages, self.answers):
                for key, gate in list(group.items()):
                    if gate.idle(now):
                        del group[key]
            self._sweep_at = now + self.api.period


_RATE_LOOPS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _RateRegistry]] = weakref.WeakKeyDictionary()


core.db.execute("CREATE TABLE IF NOT EXISTS max_poll_cursor (token_hash TEXT PRIMARY KEY, marker INTEGER NOT NULL)")
core.db.execute("CREATE TABLE IF NOT EXISTS max_ui (uid TEXT PRIMARY KEY, menu_mid TEXT, btn TEXT)")
core.db.execute("CREATE TABLE IF NOT EXISTS max_draft_ui (mid TEXT PRIMARY KEY, did INTEGER, attempt INTEGER)")
core.db.execute("CREATE TABLE IF NOT EXISTS max_draft_recipient (mid TEXT PRIMARY KEY, uid TEXT)")
core.db.execute("""CREATE TABLE IF NOT EXISTS max_approval_delivery (
    did INTEGER, attempt INTEGER, uid TEXT, slot INTEGER, mid TEXT, created REAL,
    PRIMARY KEY(did,attempt,uid,slot))""")
core.db.execute("""CREATE TABLE IF NOT EXISTS max_ui_cleanup (
    op TEXT, mid TEXT, uid TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
    next_try REAL DEFAULT 0, created REAL, last_error TEXT DEFAULT '',
    PRIMARY KEY(op,mid))""")
core.db.execute("CREATE INDEX IF NOT EXISTS max_ui_cleanup_due ON max_ui_cleanup(next_try,created)")
core.db.execute("CREATE TABLE IF NOT EXISTS max_notices (mid TEXT PRIMARY KEY, uid TEXT, remaining INTEGER)")
core.db.execute("CREATE INDEX IF NOT EXISTS max_notices_uid ON max_notices(uid)")
core.db.execute("CREATE TABLE IF NOT EXISTS max_button_cache (mid TEXT PRIMARY KEY, attachments TEXT)")
core.db.execute("""DELETE FROM max_button_cache WHERE mid NOT IN (
    SELECT u.mid FROM max_draft_ui u JOIN drafts d ON d.id=u.did
    WHERE d.status='pending' AND d.attempts=u.attempt)""")
for _row in core.db.execute("SELECT uid,btn FROM max_ui WHERE btn IS NOT NULL").fetchall():
    try:
        _old = json.loads(_row["btn"])
        core.db.execute("UPDATE max_ui SET btn=? WHERE uid=?",
                        (json.dumps({"mid": _old.get("mid")}), _row["uid"]))
    except (ValueError, AttributeError):
        core.db.execute("UPDATE max_ui SET btn=NULL WHERE uid=?", (_row["uid"],))
core.db.commit()

# Кто сейчас нажал кнопку или написал команду: сообщения-меню для этого человека считаются «шагами меню».
_NAV: contextvars.ContextVar = contextvars.ContextVar("max_nav", default=None)


def _mid(resp):
    """id отправленного сообщения из ответа MAX ({"message": {"body": {"mid": ...}}})."""
    try:
        return (resp or {})["message"]["body"]["mid"] or None
    except (KeyError, TypeError):
        return None


def _id(x):
    """MAX ждёт числовые id, а из настроек и колбэков приходят строки."""
    s = str(x)
    return int(s) if re.fullmatch(r"-?[0-9]+", s) else s


class Max(core.Adapter):
    supports_review_preflight = True
    name = "max"
    global_admin_only = False
    supports_approval_resume = True

    def __init__(self, token, channel, approvers, employees, admins=()):
        self.http = httpx.AsyncClient(base_url=API, headers={"Authorization": token}, timeout=60,
                                     verify=max_tls.create_ssl_context())
        self.channel = channel
        self.base_approvers, self.base_employees = list(approvers), list(employees)  # из настроек
        self.admins, self.approvers, self.allowed = [str(a) for a in admins], list(approvers), None
        core.refresh_people(self)  # + люди, добавленные кнопками (хранятся в базе)
        self._tasks: set[asyncio.Task] = set()
        self._processing = asyncio.Semaphore(2)
        self._send_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._upload_cache = {}
        self._upload_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._rate_token = hashlib.sha256(token.encode()).hexdigest()

    CONFIRM_ACTIONS = {"okyes", "okforce", "pubcloseyes", "delyes", "rejectphoto", "rejecttext", "rejectcustom"}

    def _confirmations(self):
        return dialog_state.PendingMap(core.db, "max_confirmation")

    def _clear_confirmation(self, uid):
        self._confirmations().pop((self.name, str(uid)), None)
        dialog_state.PendingMap(core.db, "confirmation_channels").pop((self.name, str(uid)), None)

    def _rates(self) -> _RateRegistry:
        loop = asyncio.get_running_loop()
        registries = _RATE_LOOPS.setdefault(loop, {})
        if self._rate_token not in registries:
            registries[self._rate_token] = _RateRegistry()
        return registries[self._rate_token]

    def not_sent(self, e):
        """MAX ответил отказом 4xx (кроме таймаута 408): сообщение не создано."""
        return (bool(getattr(e, "max_not_sent", False))
                or (isinstance(e, httpx.HTTPStatusError)
                    and 400 <= e.response.status_code < 500 and e.response.status_code != 408))

    async def call(self, method, path, **kw):
        preflight = kw.pop("_preflight", None)
        rate_key = str(kw.pop("_rate_key", "global"))
        rates = self._rates()
        rates.prune()
        gate = rates.api
        if path == "/answers":
            gate = rates.answers.setdefault(rate_key, _RateGate(2, shared=rates.api))
        elif path == "/messages":
            if method == "POST":
                params = kw.get("params") or {}
                target = next((f"{k}:{params[k]}" for k in ("user_id", "chat_id") if k in params), "unknown")
                gate = rates.messages.setdefault(target, _RateGate(2, shared=rates.api))
            elif method in ("PUT", "DELETE"):
                # The edit/delete API has the same documented 2 rps cap. message_id
                # does not identify its chat locally, so use a conservative shared gate.
                gate = rates.message_mutation
        await gate.wait()
        if preflight is not None:
            preflight()
        started = time.monotonic()
        try:
            r = await self.http.request(method, path, **kw)
        finally:
            if path != "/updates":
                log.info("timing stage=max_api method=%s endpoint=%s seconds=%.3f", method, path.split("/")[1], time.monotonic() - started)
        r.raise_for_status()
        result = r.json() if r.content else {}
        if isinstance(result, dict) and result.get("success") is False:
            # SimpleQueryResult допускает отказ операции даже при HTTP 200.
            raise MaxOperationRejected("MAX не выполнил запрос: " + str(result.get("message") or "success=false"))
        return result

    async def check_channel(self, channel: str) -> channels.Check:
        if not configuration.chat_id(channel):
            return channels.Check("MAX: не задан корректный ID группы или канала.")
        path = f"/chats/{int(channel)}"
        try:
            async with asyncio.timeout(5):
                chat = await self.call("GET", path)
        except httpx.HTTPStatusError as exc:
            detail = {
                401: "MAX отклонил авторизацию бота.",
                403: "MAX запретил боту доступ к чату.",
                404: "Чат не найден в MAX.",
            }.get(exc.response.status_code, "не удалось получить сведения о чате.")
            return channels.Check(f"MAX (ID {channel}): {detail}")
        except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError):
            return channels.Check(f"MAX (ID {channel}): не удалось получить сведения о чате.")
        if not isinstance(chat, dict) or chat.get("chat_id") != int(channel):
            return channels.Check(f"MAX (ID {channel}): API не подтвердил ID чата.")
        title = " ".join(str(chat.get("title") or "").split())[:200] or "без названия"
        report = f"MAX: «{title}» (ID {chat['chat_id']})"

        def result(text, access="unknown"):
            return channels.Check(text, int(channel), title, access)

        status = chat.get("status")
        if status != "active":
            status = {"removed": "удалён", "left": "бот вышел", "closed": "закрыт", "suspended": "приостановлен"}.get(
                status if isinstance(status, str) else "", "неизвестен",
            )
            return result(f"{report}\nЧат недоступен боту (статус: {status}).", "left")
        if chat.get("type") not in ("chat", "channel"):
            return result(f"{report}\nУказанный чат не является группой или каналом.", "left")
        try:
            async with asyncio.timeout(5):
                member = await self.call("GET", f"{path}/members/me")
        except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError):
            return result(f"{report}\nНе удалось проверить права бота.")
        if not isinstance(member, dict) or not isinstance(member.get("is_admin"), bool):
            return result(f"{report}\nAPI не вернул сведения о роли бота.")

        role = "владелец" if member.get("is_owner") else "администратор" if member["is_admin"] else "участник"
        reported = member.get("permissions")
        permissions = None
        if isinstance(reported, list) and len(reported) <= 20 and all(
            isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", value) for value in reported
        ):
            permissions = list(dict.fromkeys(reported))
        report += f"\nРоль бота: {role}."
        if permissions is not None:
            report += f" Права API: {', '.join(permissions) or 'нет'}."
        if chat["type"] == "channel" and not member.get("is_owner"):
            can_publish = None if permissions is None else bool({"write", "post_edit_delete_message"}.intersection(permissions))
            if not member["is_admin"] or can_publish is False:
                return result(f"{report}\nУ бота нет права публикации в канале.", "blocked")
            if can_publish is None:
                return result(f"{report}\nMAX не сообщил право публикации.")
        if chat["type"] == "channel":
            return result(f"{report}\nПубликация разрешена.", "admin")
        if not member["is_admin"] and not member.get("is_owner"):
            return result(f"{report}\nБот не администратор группы.", "member")
        return result(report, "admin")

    # --- отправка ---
    def forget_uploads(self, paths):
        for path in paths:
            self._upload_cache.pop(str(Path(path).resolve()), None)

    async def _cached_upload(self, path, kind, force=False):
        key = str(Path(path).resolve())
        lock = self._upload_locks.setdefault(key, asyncio.Lock())
        async with lock:
            stat = Path(path).stat()
            signature = (stat.st_size, stat.st_mtime_ns, kind)
            entry = self._upload_cache.get(key)
            if not force and entry and entry[0] == signature and time.monotonic() < entry[2]:
                log.info("timing stage=max_upload cache=hit kind=%s", kind)
                return entry[1]
            upload = self._upload_video if kind == "video" else self._upload_image
            started = time.monotonic()
            try:
                token = await upload(path)
            finally:
                log.info("timing stage=max_upload kind=%s seconds=%.3f", kind, time.monotonic() - started)
            if key not in self._upload_cache and len(self._upload_cache) >= UPLOAD_CACHE_LIMIT:
                del self._upload_cache[next(iter(self._upload_cache))]
            self._upload_cache[key] = (signature, token, time.monotonic() + 600)
            return token

    async def _upload_image(self, path) -> str:
        info = await self.call("POST", "/uploads", params={"type": "image"})
        with open(path, "rb") as f:  # обычный файл: в «async with» его нельзя, поэтому отдельный «with»
            async with httpx.AsyncClient(timeout=120) as c:
                r = await c.post(info["url"], files={"data": ("photo.jpg", f, "image/jpeg")})
        r.raise_for_status()
        return next(iter(r.json()["photos"].values()))["token"]

    async def _upload_video(self, path) -> str:
        """Для видео MAX отдаёт токен уже в ответе на POST /uploads (по документации; с реальным токеном не проверено)."""
        info = await self.call("POST", "/uploads", params={"type": "video"})
        with open(path, "rb") as f:
            async with httpx.AsyncClient(timeout=600) as c:
                r = await c.post(info["url"], files={"data": (os.path.basename(path), f, "video/mp4")})
        r.raise_for_status()
        token = info.get("token")
        if not token:  # на случай, если токен придёт в ответе на загрузку файла
            try:
                token = (r.json() or {}).get("token")
            except ValueError:
                token = None
        if not token:
            raise RuntimeError("MAX не вернул токен загруженного видео")
        return token

    # --- состояние интерфейса: одно меню и одна кнопка «Меню админа» на человека ---
    def _ui(self, uid) -> dict:
        r = core.db.execute("SELECT menu_mid, btn FROM max_ui WHERE uid=?", (str(uid),)).fetchone()
        try:
            btn = json.loads(r["btn"]) if r and r["btn"] else None
        except ValueError:
            btn = None
        return {"menu": r["menu_mid"] if r else None, "btn": btn}

    def _ui_set(self, uid, menu=..., btn=...):
        cur = self._ui(uid)
        if menu is not ...:
            cur["menu"] = menu
        if btn is not ...:
            cur["btn"] = btn
        core.db.execute("INSERT OR REPLACE INTO max_ui(uid, menu_mid, btn) VALUES(?,?,?)",
                        (str(uid), cur["menu"], json.dumps(cur["btn"], ensure_ascii=False) if cur["btn"] else None))
        core.db.commit()

    def _queue_ui_cleanup(self, op, mid, uid=None, delay=0):
        if not mid:
            return
        now = time.time()
        core.db.execute("""INSERT INTO max_ui_cleanup(op,mid,uid,next_try,created)
                           VALUES(?,?,?,?,?) ON CONFLICT(op,mid) DO UPDATE SET
                           uid=CASE WHEN excluded.uid!='' THEN excluded.uid ELSE max_ui_cleanup.uid END,
                           next_try=MIN(max_ui_cleanup.next_try,excluded.next_try)""",
                        (op, str(mid), str(uid or ""), now + max(0, delay), now))
        core.db.commit()

    async def _delete(self, mid, uid=None, queue_on_fail=True, *, review_cleanup=False):
        """Удаляет своё сообщение. 404 означает, что желаемое состояние уже достигнуто."""
        try:
            result = await self.call("DELETE", "/messages", params={"message_id": mid})
            if isinstance(result, dict) and result.get("success") is False:
                raise RuntimeError("MAX не подтвердил удаление сообщения")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                if review_cleanup and exc.response.status_code in (403, 405):
                    log.warning("MAX запретил удаление карточки %s", mid)
                    return None  # удаление недоступно, попробуем снять кнопки
                if queue_on_fail:
                    self._queue_ui_cleanup("delete", mid, uid)
                log.warning("не удалось удалить сообщение %s", mid, exc_info=True)
                return False
        except Exception:
            if queue_on_fail:
                self._queue_ui_cleanup("delete", mid, uid)
            log.warning("не удалось удалить сообщение %s", mid, exc_info=True)
            return False
        self._forget_deleted_ui(mid, uid)
        return True

    def _forget_deleted_ui(self, mid, uid):
        if uid is not None:
            ui = self._ui(uid)
            remove_menu = ui["menu"] == mid
            remove_btn = (ui["btn"] or {}).get("mid") == mid
            if remove_menu or remove_btn:
                self._ui_set(uid, menu=None if remove_menu else ..., btn=None if remove_btn else ...)
        for table in ("max_button_cache", "max_draft_ui", "max_draft_recipient", "max_approval_delivery", "max_notices", "max_ui_cleanup"):
            core.db.execute(f"DELETE FROM {table} WHERE mid=?", (mid,))
        core.db.commit()

    @staticmethod
    def _forget_draft_keyboard(mid):
        for table in ("max_button_cache", "max_draft_ui", "max_draft_recipient"):
            core.db.execute(f"DELETE FROM {table} WHERE mid=?", (mid,))

    async def _strip_admin_button(self, prev: dict, draft_buttons=False, replacement=None, queue_on_fail=True):
        lock = self._send_locks.setdefault("message:" + str(prev["mid"]), asyncio.Lock())
        async with lock:
            ok = await self._edit_buttons(prev, draft_buttons, replacement)
        if ok is not True and replacement is None and queue_on_fail:
            self._queue_ui_cleanup("strip_draft" if draft_buttons else "strip_admin", prev["mid"])
        return ok

    @staticmethod
    def _filter_buttons(rows, draft_buttons, private_uid, remove_payload):
        if remove_payload is not None:
            return [[b for b in row if b.get("type") != "callback" or b.get("payload") != remove_payload]
                    for row in rows]
        if private_uid is not None:
            return [[b for b in row if b.get("type") != "callback"] for row in rows]
        if draft_buttons:
            return [[b for b in row if not spaces.payload(b).startswith("d:")] for row in rows]
        return [[b for b in row if spaces.payload(b) != "m:admin"] for row in rows]

    def _edited_attachments(self, body, draft_buttons, replacement, private_uid, remove_payload):
        atts = []
        shortcut_rows = []
        source_rows = []
        removed = False
        for att in body.get("attachments") or []:
            kind, payload = att["type"], att["payload"]
            if kind == "inline_keyboard":
                if replacement is not None:
                    source_rows += [[b for b in row if spaces.payload(b).startswith("d:source:")]
                                    for row in payload["buttons"]]
                    shortcut_rows += [[b for b in row if spaces.payload(b) in ("m:admin", "m:pending:all")]
                                      for row in payload["buttons"]]
                    continue
                rows = self._filter_buttons(payload["buttons"], draft_buttons, private_uid, remove_payload)
                removed = removed or rows != payload["buttons"]
                rows = [row for row in rows if row]
                if rows:
                    atts.append({"type": kind, "payload": {"buttons": rows}})
            elif kind in ("image", "video"):
                atts.append({"type": kind, "payload": {"token": payload["token"]}})
            else:
                return None, False  # не теряем незнакомые вложения при замене клавиатуры
        if replacement is not None:
            rows = ([row for row in source_rows if row]
                    + spaces.namespace(replacement, getattr(self, "workspace_id", None))
                    + [row for row in shortcut_rows if row])
            if rows:
                atts.append({"type": "inline_keyboard", "payload": {"buttons": rows}})
        return atts, removed

    async def _edit_buttons(self, prev, draft_buttons=False, replacement=None, use_cache=True, *,
                            private_uid=None, remove_payload=None):
        """Правит клавиатуру сообщения с сохранением текста и вложений.
        По документации MAX вложения при правке заменяются целиком, поэтому передаём их заново (те же токены)."""
        cached = (core.db.execute("SELECT attachments FROM max_button_cache WHERE mid=?", (prev["mid"],)).fetchone()
                  if use_cache and private_uid is None else None)
        try:
            if cached:
                body = {"attachments": json.loads(cached[0]), "markup": True}
            else:
                message = await self.call("GET", "/messages/" + quote(str(prev["mid"]), safe=""))
                body = message["body"]
                if private_uid is not None:
                    recipient = message.get("recipient") or {}
                    if (recipient.get("chat_type") != "dialog" or str(recipient.get("user_id")) != str(private_uid)
                            or body.get("mid") != prev["mid"]):
                        return True
            atts, removed = self._edited_attachments(body, draft_buttons, replacement, private_uid, remove_payload)
            if atts is None:
                return
            if private_uid is not None and not removed:
                return True
            edit: dict[str, Any] = {"attachments": atts}
            if not body.get("markup"):
                edit["text"] = body.get("text") or ""
                if body.get("format") in ("html", "markdown"):
                    edit["format"] = body["format"]
            # У форматированного сообщения меняем только вложения: текст и ссылки
            # остаются в MAX без повторного преобразования разметки.
            await self.call("PUT", "/messages", params={"message_id": prev["mid"]}, json=edit)
            # Не кешируем текст или разметку, только запросные токены и клавиатуру.
            if not draft_buttons:
                core.db.execute("UPDATE max_button_cache SET attachments=? WHERE mid=?",
                                (json.dumps(atts, ensure_ascii=False), prev["mid"]))
                core.db.commit()
            return True
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
                return replacement is None
            if cached:
                core.db.execute("DELETE FROM max_button_cache WHERE mid=?", (prev["mid"],))
                core.db.commit()
                return await self._edit_buttons(prev, draft_buttons, replacement, use_cache=False)
            log.warning("не удалось обновить кнопки сообщения %s", prev.get("mid"), exc_info=True)

    async def _strip_participant_menu(self, mid, uid):
        if core.is_admin(self, uid):
            return True
        lock = self._send_locks.setdefault("message:" + str(mid), asyncio.Lock())
        async with lock:
            return await self._edit_buttons({"mid": mid}, private_uid=uid)

    async def _hide_consumed_button(self, mid, uid, payload):
        lock = self._send_locks.setdefault("message:" + str(mid), asyncio.Lock())
        try:
            async with asyncio.timeout(3), lock:
                await self._edit_buttons({"mid": mid}, private_uid=uid, remove_payload=payload)
        except TimeoutError:
            log.warning("не удалось вовремя убрать использованную кнопку из сообщения %s", mid)

    def _queue_terminal_review_cleanup(self):
        now = time.time()
        # Old releases queued replaced cards as ordinary deletions. Give them
        # the bounded retries and keyboard fallback used for closed cards.
        core.db.execute("""UPDATE OR IGNORE max_ui_cleanup AS q
                           SET op='delete_review',next_try=?,attempts=0
                           WHERE q.op='delete' AND EXISTS (
                               SELECT 1 FROM max_draft_ui u JOIN drafts d ON d.id=u.did
                               LEFT JOIN max_draft_recipient r ON r.mid=u.mid
                               WHERE u.mid=q.mid AND (d.status IN ('published','deleted','expired')
                                   OR (d.attempts>u.attempt AND q.uid=r.uid)))
                           AND NOT EXISTS (
                               SELECT 1 FROM max_ui_cleanup s WHERE s.mid=q.mid AND s.op='strip_review')""", (now,))
        core.db.execute("""DELETE FROM max_ui_cleanup AS q WHERE q.op='delete' AND EXISTS (
                               SELECT 1 FROM max_ui_cleanup s WHERE s.mid=q.mid
                               AND s.op IN ('delete_review','strip_review'))""")
        core.db.execute("""INSERT INTO max_ui_cleanup(op,mid,uid,next_try,created)
                           SELECT 'delete_review',u.mid,COALESCE(r.uid,(
                               SELECT a.uid FROM max_approval_delivery a
                               WHERE a.did=u.did AND a.attempt=u.attempt AND a.mid=u.mid LIMIT 1
                           ),''),?,?
                           FROM max_draft_ui u JOIN drafts d ON d.id=u.did
                           LEFT JOIN max_draft_recipient r ON r.mid=u.mid
                           WHERE d.status IN ('published','deleted','expired')
                           AND NOT EXISTS (SELECT 1 FROM max_ui_cleanup q WHERE q.mid=u.mid
                                           AND q.op IN ('delete','delete_review','strip_review','hide_review'))
                           ORDER BY u.mid LIMIT ?""", (now, now, REVIEW_CLEANUP_BATCH))
        core.db.execute("""DELETE FROM max_ui_cleanup WHERE op='strip_draft' AND mid IN
                           (SELECT mid FROM max_ui_cleanup WHERE op='delete_review')""")
        core.db.commit()

    @staticmethod
    def _fallback_review_cleanup(mid):
        core.db.execute("""UPDATE max_ui_cleanup SET op='strip_review',attempts=0,next_try=?,last_error=''
                           WHERE op='delete_review' AND mid=?""", (time.time(), mid))
        core.db.commit()
        return True

    async def _delete_review_card(self, mid, uid):
        row = core.db.execute("""SELECT u.did,u.attempt,d.status FROM max_draft_ui u JOIN drafts d ON d.id=u.did
                                 WHERE u.mid=?""", (mid,)).fetchone()
        if not row:
            return True
        if uid is None:
            if row["status"] not in ("published", "deleted", "expired"):
                return True  # active cards are retired only for a known recipient
            # Legacy rows may represent other menus with draft callbacks. Verify
            # the original delivery keyboard in a private dialog before deleting.
            try:
                message = await self.call("GET", "/messages/" + quote(mid, safe=""))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    self._forget_deleted_ui(mid, uid)
                    return True
                return None if exc.response.status_code in (403, 405) else False
            except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError):
                return False
            recipient = message.get("recipient") if isinstance(message, dict) else None
            if isinstance(recipient, dict) and recipient.get("chat_type") in ("chat", "channel"):
                self._forget_draft_keyboard(mid)
                return True
            uid = self._review_card_recipient(message, mid, row["did"], row["attempt"])
            if uid is None:
                return None
            core.db.execute("UPDATE max_ui_cleanup SET uid=? WHERE op='delete_review' AND mid=?", (uid, mid))
            core.db.commit()
        return await self._delete(mid, uid, queue_on_fail=False, review_cleanup=True)

    @staticmethod
    def _review_card_recipient(message, mid, did, attempt):
        suffix = f":{did}:{attempt}"
        try:
            recipient = message["recipient"]
            body = message["body"]
            if recipient.get("chat_type") != "dialog" or body.get("mid") != mid:
                return None
            uid = recipient.get("user_id")
            if not isinstance(uid, (int, str)) or not str(uid):
                return None
            actions = {p.split(":")[1] for att in body.get("attachments") or [] if att["type"] == "inline_keyboard"
                       for row in att["payload"]["buttons"] for button in row if button.get("type") == "callback"
                       if (p := spaces.payload(button)).startswith("d:") and p.endswith(suffix) and p.count(":") == 3}
        except (AttributeError, IndexError, KeyError, TypeError):
            return None
        actions.discard("source")
        actions.discard("video_analysis")
        actions.discard("hide")
        actions = {action for action in actions if not review_media.PANEL_ACTION.fullmatch(action)}
        if actions == {"del", "ok", "change"} or (
                len(actions) == 3 and {"del", "redo"} <= actions and any(re.fullmatch(r"choose_[0-9]+", action) for action in actions)):
            return str(uid)
        return None

    async def _process_ui_cleanup(self, limit=20, *, review_mids=()):
        # Immediate delivery cleanup and the maintenance worker share the same queue.
        lock = self._send_locks.setdefault("ui-cleanup", asyncio.Lock())
        async with lock:
            await self._drain_ui_cleanup(limit, review_mids)

    async def _cleanup_review_card(self, op, mid, uid, attempts, review_deadline):
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout_at(min(review_deadline, loop.time() + REVIEW_CLEANUP_TIMEOUT)):
                if op == "delete_review":
                    ok = await self._delete_review_card(mid, uid)
                elif op == "hide_review":
                    ok = await self._hide_review_card(mid, uid, last_attempt=attempts >= REVIEW_CLEANUP_ATTEMPTS)
                else:
                    ok = await self._strip_admin_button({"mid": mid}, draft_buttons=True, queue_on_fail=False)
        except TimeoutError:
            ok = False
        if op == "delete_review" and (ok is None or (not ok and attempts >= REVIEW_CLEANUP_ATTEMPTS)):
            ok = self._fallback_review_cleanup(mid)
        elif op == "strip_review" and not ok and attempts >= REVIEW_CLEANUP_ATTEMPTS:
            log.warning("MAX не позволил убрать кнопки устаревшей карточки %s", mid)
            ok = True
        elif op == "hide_review" and not ok and attempts >= REVIEW_CLEANUP_ATTEMPTS:
            log.warning("MAX не позволил скрыть карточку %s", mid)
            ok = True  # leave its tracking intact so the administrator can try again
        return ok

    async def _drain_ui_cleanup(self, limit, review_mids):
        now = time.time()
        loop = asyncio.get_running_loop()
        review_deadline = loop.time() + REVIEW_CLEANUP_BUDGET
        where = "next_try<=?"
        args: tuple = (now,)
        if review_mids:
            target = review_mids[:limit]
            where += f" AND op IN ('delete_review','hide_review') AND mid IN ({','.join('?' for _ in target)})"
            args += tuple(target)
        rows = core.db.execute("SELECT * FROM max_ui_cleanup WHERE " + where + " ORDER BY created LIMIT ?",
                               (*args, limit)).fetchall()
        for row in rows:
            op, mid, uid = row["op"], row["mid"], row["uid"] or None
            attempts = row["attempts"] + 1
            if op == "delete":
                ok = await self._delete(mid, uid, queue_on_fail=False)
            elif op in ("delete_review", "strip_review", "hide_review"):
                if loop.time() >= review_deadline:
                    continue
                ok = await self._cleanup_review_card(op, mid, uid, attempts, review_deadline)
            elif op == "forget_notice":
                core.db.execute("DELETE FROM max_notices WHERE mid=?", (mid,))
                ok = True
            elif op == "strip_participant":
                ok = await self._strip_participant_menu(mid, uid)
                if not ok and attempts >= REVIEW_CLEANUP_ATTEMPTS:
                    log.warning("MAX не позволил убрать старое меню участника %s", mid)
                    ok = True
            elif op in ("strip_admin", "strip_draft"):
                if op == "strip_draft" and core.db.execute("""SELECT 1 FROM max_draft_recipient r
                        JOIN max_draft_ui u ON u.mid=r.mid JOIN drafts d ON d.id=u.did WHERE r.mid=?""", (mid,)).fetchone():
                    core.db.execute("DELETE FROM max_ui_cleanup WHERE op=? AND mid=?", (op, mid))
                    core.db.commit()
                    continue
                ok = await self._strip_admin_button({"mid": mid}, draft_buttons=op == "strip_draft",
                                                    queue_on_fail=False)
            else:
                ok = True
            if ok is True:
                if op in ("strip_draft", "strip_review"):
                    self._forget_draft_keyboard(mid)
                core.db.execute("DELETE FROM max_ui_cleanup WHERE op=? AND mid=?", (op, mid))
                core.db.commit()
                continue
            delay = min(30 * 2 ** (attempts - 1), 3600) if attempts < 8 else 6 * 3600
            core.db.execute("""UPDATE max_ui_cleanup SET attempts=?,next_try=?,last_error=?
                               WHERE op=? AND mid=?""",
                            (attempts, now + delay, "MAX UI operation failed", op, mid))
            core.db.commit()

    async def cleanup_stale_buttons(self):
        self._queue_terminal_review_cleanup()
        await self._process_ui_cleanup()
        for path, entry in list(self._upload_cache.items()):
            if time.monotonic() >= entry[2] or not Path(path).exists():
                self._upload_cache.pop(path, None)
        stale = ("SELECT u.* FROM max_draft_ui u LEFT JOIN drafts d ON d.id=u.did "
                 "WHERE (d.id IS NULL OR (d.status='pending' AND d.attempts!=u.attempt "
                 "AND NOT EXISTS (SELECT 1 FROM max_draft_recipient r WHERE r.mid=u.mid) "
                 "AND NOT EXISTS (SELECT 1 FROM max_approval_delivery a WHERE a.mid=u.mid))) "
                 "AND NOT EXISTS (SELECT 1 FROM max_ui_cleanup q WHERE q.mid=u.mid "
                 "AND q.op IN ('delete','strip_draft','delete_review','strip_review','hide_review')) ")
        cursor = getattr(self, "_stale_cursor", "")
        rows = core.db.execute(stale + "AND u.mid>? ORDER BY u.mid LIMIT 20", (cursor,)).fetchall()
        if not rows and cursor:
            rows = core.db.execute(stale + "ORDER BY u.mid LIMIT 20").fetchall()
        for row in rows:
            # A permanently uneditable message must not starve all later cleanups.
            self._stale_cursor = row["mid"]
            if await self._strip_admin_button({"mid": row["mid"]}, draft_buttons=True):
                self._forget_draft_keyboard(row["mid"])
                core.db.commit()

    async def _send(self, target: dict, post: str, photo: str | None = None, buttons=None, silent=False, video=None, media=None,
                    admin_menu=True, preflight=None):
        if admin_menu and "user_id" in target:
            lock = self._send_locks.setdefault(str(target["user_id"]), asyncio.Lock())
            async with lock:
                return await self._send_inner(target, post, photo, buttons, silent, video, media, admin_menu, preflight)
        return await self._send_inner(target, post, photo, buttons, silent, video, media, admin_menu, preflight)

    def _prepare_keyboard(self, target, buttons, with_admin):
        base_buttons = [[dict(button) for button in row] for row in (buttons or [])]  # без кнопки админа: нужны, чтобы потом её убрать
        if "user_id" in target:
            issued = []
            for row in base_buttons:
                for button in row:
                    parts = str(button.get("payload", "")).split(":")
                    if len(parts) == 4 and parts[0] == "d" and parts[1] in self.CONFIRM_ACTIONS:
                        nonce = secrets.token_urlsafe(12)
                        button["payload"] += ":" + nonce
                        issued.append(button["payload"])
            if issued:
                key = (self.name, str(target["user_id"]))
                self._confirmations()[key] = issued
                channels = publication.PROMPT_CHANNELS.get()
                if channels is None:
                    draft = core.get(int(issued[0].split(":")[2]))
                    channels = json.loads((draft or {}).get("publication_channels") or "{}")
                dialog_state.PendingMap(core.db, "confirmation_channels")[key] = {
                    p: publication.CLOSURE_SNAPSHOT.get() if p.startswith("d:pubcloseyes:") else channels for p in issued}
        buttons = [list(row) for row in base_buttons]
        if with_admin and not any(spaces.payload(b) == "m:admin" for row in buttons for b in row):
            # Кнопка стоит только под последним сообщением: при отправке нового она убирается из прежнего.
            # Не меняем переданную клавиатуру: она может использоваться для других получателей.
            menu_payload = "w:0:m:admin" if spaces.global_admin(target["user_id"]) else "m:admin"
            buttons.append([{"type": "callback", "text": "⚙️ Меню админа", "payload": menu_payload}])
        return base_buttons, buttons

    async def _upload_items(self, items, *, force=False):
        attachments = []
        try:
            for item in items:
                token = await self._cached_upload(item["path"], item["type"], force=force)
                attachments.append({"type": item["type"], "payload": {"token": token}})
        except Exception as exc:
            # No message was accepted before this upload (including a rejected token).
            setattr(exc, "max_not_sent", True)
            raise
        return attachments

    async def _post_message(self, target, body, upload_items, has_video, preflight):
        tries, pause = (30, 2.0) if has_video else (6, 1.5)
        refreshed = False
        for i in range(tries):  # MAX отвечает "attachment.not.ready", пока вложение обрабатывается
            try:
                if preflight is not None:
                    preflight()
                resp = await self.call("POST", "/messages", params=target, json=body, _preflight=preflight)
                return resp
            except httpx.HTTPStatusError as e:
                if i == tries - 1:
                    raise
                if "not.ready" in e.response.text:
                    await asyncio.sleep(min(pause * (1.6 ** i), 15.0))
                    continue
                if (refreshed or not upload_items or e.response.status_code not in (400, 404, 422)
                        or "attachment" not in e.response.text.lower()):
                    raise
                refreshed = True
                body["attachments"][:len(upload_items)] = await self._upload_items(upload_items, force=True)

    @staticmethod
    def _remember_draft_buttons(mid, base_buttons, attachments):
        if not mid:
            return
        for row in base_buttons:
            for button in row:
                parts = str(button.get("payload", "")).split(":")
                if len(parts) == 4 and parts[0] == "d" and parts[2].isdigit() and parts[3].isdigit():
                    did, attempt = int(parts[2]), int(parts[3])
                    core.db.execute("INSERT OR REPLACE INTO max_draft_ui VALUES(?,?,?)", (mid, did, attempt))
                    current = core.get(did)
                    if current and current["status"] == "pending" and current["attempts"] == attempt:
                        core.db.execute("INSERT OR REPLACE INTO max_button_cache VALUES(?,?)", (mid, json.dumps(attachments, ensure_ascii=False)))
                    core.db.commit()

    async def _after_private_message(self, uid, mid, post, with_admin):
        prev = self._ui(uid)["btn"]
        current = prev
        if not with_admin:
            current = None
        elif mid:
            current = {"mid": mid}
        if current != prev:
            self._ui_set(uid, btn=current)
        if prev and prev.get("mid") and (not current or prev["mid"] != current["mid"]):
            await self._strip_admin_button(prev)
        if not mid:
            return
        uid = str(uid)
        core.db.execute("UPDATE max_notices SET remaining=remaining-1 WHERE uid=?", (uid,))
        core.db.commit()
        for notice in core.db.execute("SELECT mid FROM max_notices WHERE uid=? AND remaining<=0", (uid,)).fetchall():
            if await self._delete(notice["mid"], uid):
                core.db.execute("DELETE FROM max_notices WHERE mid=?", (notice["mid"],))
                core.db.commit()
        if post == core.STALE_DRAFT_NOTICE:
            core.db.execute("INSERT OR REPLACE INTO max_notices(mid,uid,remaining) VALUES(?,?,3)", (mid, uid))
            self._queue_ui_cleanup("forget_notice", mid, delay=storage.QUEUE_HISTORY_TTL)

    async def _send_inner(self, target, post, photo=None, buttons=None, silent=False, video=None, media=None, admin_menu=True,
                          preflight=None):
        target = {k: _id(v) for k, v in target.items()}  # user_id/chat_id — числами
        if preflight is not None:
            preflight()
        with_admin = bool(admin_menu and "user_id" in target and core.is_admin(self, target["user_id"]))
        base_buttons, buttons = self._prepare_keyboard(target, buttons, with_admin)
        upload_items = media or []
        if not media and (video or photo):
            upload_items = [{"type": "video" if video else "image", "path": video or photo}]
        attachments = await self._upload_items(upload_items)
        if buttons:
            attachments.append({"type": "inline_keyboard", "payload": {"buttons": spaces.namespace(buttons, getattr(self, "workspace_id", None))}})
        body = {"text": post, "attachments": attachments}
        if isinstance(post, post_footer.LinkedPost):
            body["format"] = "html"
        if silent:
            body["notify"] = False  # без звука (по документации MAX; с реальным токеном не проверено)
        has_video = video or any(item["type"] == "video" for item in upload_items)
        resp = await self._post_message(target, body, upload_items, has_video, preflight)
        mid = _mid(resp)
        self._remember_draft_buttons(mid, base_buttons, attachments)
        if admin_menu and "user_id" in target:
            await self._after_private_message(target["user_id"], mid, post, with_admin)
        return resp

    async def _approval_delivery_mid(self, did, attempt, uid, slot):
        row = core.db.execute("""SELECT mid FROM max_approval_delivery
                                 WHERE did=? AND attempt=? AND uid=? AND slot=?""",
                              (did, attempt, str(uid), slot)).fetchone()
        if not row or not row["mid"]:
            return None
        mid = row["mid"]
        try:
            await self.call("GET", "/messages/" + quote(str(mid), safe=""))
            return mid
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        # Confirmed absent: stale delivery state must not suppress a resend.
        core.db.execute("""DELETE FROM max_approval_delivery
                           WHERE did=? AND attempt=? AND uid=? AND slot=?""",
                        (did, attempt, str(uid), slot))
        for table in ("max_button_cache", "max_draft_ui", "max_draft_recipient", "max_notices", "max_ui_cleanup"):
            core.db.execute(f"DELETE FROM {table} WHERE mid=?", (mid,))
        core.db.commit()
        return None

    def invalidate_approval_revision(self, did, attempt):
        """Abandon a rolled-back UI revision without ever making its buttons current again."""
        targets = {}
        rows = core.db.execute("""SELECT u.mid, COALESCE(r.uid,'') AS uid
                                  FROM max_draft_ui u
                                  LEFT JOIN max_draft_recipient r ON r.mid=u.mid
                                  WHERE u.did=? AND u.attempt=?""", (did, attempt)).fetchall()
        for row in rows:
            targets[row["mid"]] = row["uid"]
        for row in core.db.execute("""SELECT mid,uid FROM max_approval_delivery
                                      WHERE did=? AND attempt=?""", (did, attempt)).fetchall():
            targets[row["mid"]] = targets.get(row["mid"]) or row["uid"]
        for mid, uid in targets.items():
            self._queue_ui_cleanup("delete", mid, uid or None)
        core.db.execute("DELETE FROM max_approval_delivery WHERE did=? AND attempt=?", (did, attempt))
        core.db.commit()

    def _save_approval_delivery(self, did, attempt, uid, slot, mid):
        if mid:
            core.db.execute("""INSERT OR REPLACE INTO max_approval_delivery
                               (did,attempt,uid,slot,mid,created) VALUES(?,?,?,?,?,?)""",
                            (did, attempt, str(uid), slot, str(mid), time.time()))
            core.db.commit()

    async def _record_draft_delivery(self, slots, approver, did, attempt):
        """Retire old cards only after this recipient has received the complete new set."""
        uid = str(approver)
        slots = {slot: str(mid) for slot, mid in slots.items() if mid}
        if not slots:
            return
        mids = list(slots.values())
        # Capture the prior journal before replacing slots. Some older cards only have this recipient record.
        placeholders = ",".join("?" for _ in mids)
        old = [row["mid"] for row in core.db.execute(
            f"""SELECT u.mid FROM max_draft_ui u
                WHERE u.did=? AND u.attempt<=? AND u.mid NOT IN ({placeholders})
                AND (EXISTS (SELECT 1 FROM max_draft_recipient r WHERE r.mid=u.mid AND r.uid=?)
                  OR EXISTS (SELECT 1 FROM max_approval_delivery a WHERE a.mid=u.mid AND a.uid=?))
                AND NOT EXISTS (SELECT 1 FROM max_ui_cleanup q WHERE q.mid=u.mid AND q.op IN ('strip_review','hide_review'))""",
            (did, attempt, *mids, uid, uid))]
        core.db.executemany("INSERT OR REPLACE INTO max_draft_recipient(mid,uid) VALUES(?,?)",
                            [(mid, uid) for mid in mids])
        now = time.time()
        core.db.executemany("INSERT OR REPLACE INTO max_approval_delivery(did,attempt,uid,slot,mid,created) VALUES(?,?,?,?,?,?)",
                            [(did, attempt, uid, slot, mid, now) for slot, mid in slots.items()])
        core.db.executemany("""INSERT OR IGNORE INTO max_ui_cleanup(op,mid,uid,next_try,created)
                                VALUES('delete_review',?,?,?,?)""", [(mid, uid, now, now) for mid in old])
        core.db.executemany("DELETE FROM max_ui_cleanup WHERE mid=? AND op IN ('delete','strip_draft')",
                            [(mid,) for mid in old])
        core.db.commit()
        if old:
            try:
                await self._process_ui_cleanup(review_mids=old)
            except Exception:
                log.warning("не удалось сразу удалить предыдущие карточки черновика %s", did, exc_info=True)

    async def _hide_review_card(self, mid, uid, *, last_attempt):
        result = await self._delete_review_card(mid, uid)
        if result is True or (result is False and not last_attempt):
            return result
        try:
            await self._edit_menu_message(mid, {"text": "Карточка закрыта. Пост доступен в «На проверке».",
                                                "attachments": []}, None)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                return False
        except (httpx.RequestError, MaxOperationRejected):
            return False
        self._forget_deleted_ui(mid, uid)
        return True

    async def _hide_review(self, uid, did, attempt, pressed):
        lock = self._send_locks.setdefault(f"approval:{did}:{uid}", asyncio.Lock())
        async with lock:
            draft = core.get(did)
            if not pressed or not core.can_manage_draft(self, uid, draft):
                return
            rows = core.db.execute("""SELECT u.mid,u.attempt FROM max_draft_ui u
                                     WHERE u.did=? AND u.attempt<=?
                                     AND (EXISTS (SELECT 1 FROM max_draft_recipient r WHERE r.mid=u.mid AND r.uid=?)
                                       OR EXISTS (SELECT 1 FROM max_approval_delivery a
                                                  WHERE a.did=u.did AND a.attempt=u.attempt AND a.uid=? AND a.mid=u.mid))
                                     ORDER BY u.attempt DESC,u.mid""", (did, attempt, str(uid), str(uid))).fetchall()
            if not any(row["mid"] == pressed and row["attempt"] == attempt for row in rows):
                return
            mids = [row["mid"] for row in rows]
            now = time.time()
            if draft["attempts"] == attempt and draft["status"] in ("pending", "publishing", "regenerating"):
                options = json.loads(draft.get("candidates") or "[]")
                slots = [index for index, option in enumerate(options) if option.get("post")] if options else [-1]
                # An empty message ID acknowledges delivery without restoring a card after a restart.
                core.db.executemany("""INSERT OR REPLACE INTO max_approval_delivery(did,attempt,uid,slot,mid,created)
                                        VALUES(?,?,?,?,'',?)""", [(did, attempt, str(uid), slot, now) for slot in slots])
            core.db.executemany("""INSERT OR IGNORE INTO max_ui_cleanup(op,mid,uid,next_try,created)
                                    VALUES('hide_review',?,?,?,?)""", [(mid, str(uid), now, now) for mid in mids])
            core.db.executemany("DELETE FROM max_ui_cleanup WHERE mid=? AND op IN ('delete','delete_review','strip_review','strip_draft')",
                                [(mid,) for mid in mids])
            core.db.commit()
            await self._process_ui_cleanup(review_mids=mids)

    async def send_for_approval(self, approver, did, photo, post, silent=False, video=None, media=None, resume=False):
        lock = self._send_locks.setdefault(f"approval:{did}:{approver}", asyncio.Lock())
        async with lock:
            await self._send_approval(approver, did, photo, post, silent, video, media, resume)

    async def _send_approval(self, approver, did, photo, post, silent, video, media, resume):
        expected_attempt: int | None = None

        def require_access():
            current = core.get(did)
            if not current or not core.can_manage_draft(self, approver, current):
                exc = PermissionError(f"получатель {approver} больше не имеет доступа к черновику {did}")
                setattr(exc, "max_not_sent", True)
                raise exc
            if expected_attempt is not None and current["attempts"] != expected_attempt:
                raise RuntimeError("Версия черновика изменилась до отправки карточки")
            return current

        d = require_access()
        n = d["attempts"]
        expected_attempt = n
        if resume and core.db.execute("""SELECT 1 FROM max_approval_delivery
                                        WHERE did=? AND attempt=? AND uid=? AND mid=''""", (did, n, str(approver))).fetchone():
            return
        settings = post_footer.for_draft(did)
        unpublished = not core._parse_marks(d.get("published_to")) and d.get("publish_progress") in (None, "", "{}")
        if unpublished:
            post = comparison.strip_review_labels(post, d)
        preview = dict(settings)
        if not preview.get("max"):
            preview["max"] = preview.get("tg", "")
        inbox = []
        if spaces.INSTALLED and spaces.global_admin(approver):
            inbox = [[{"type": "callback", "text": REVIEW_ALL_BUTTON, "payload": "w:0:m:pending:all"}]]

        def heading_button(label):
            return [[{"type": "callback", "text": label[:128], "payload": f"d:source:{did}:{n}"}]] if label else []

        workspace_button = heading_button(spaces.review_workspace_name())
        analysis_rows = video_analysis.card_rows(d)
        options = json.loads(d.get("candidates") or "[]")
        if options:
            delivered_mids = {}
            try:
                for index, option in enumerate(options):
                    if not option.get("post"):
                        if not await self._approval_delivery_mid(did, n, approver, index):
                            require_access()
                            resp = await self.notify(
                                approver, f"Модель {option['model']}: не удалось подготовить вариант. {option.get('error', '')}")
                            self._save_approval_delivery(did, n, approver, index, _mid(resp))
                        continue
                    saved_mid = await self._approval_delivery_mid(did, n, approver, index) if resume else None
                    if saved_mid:
                        delivered_mids[index] = saved_mid
                        continue
                    option_post = comparison.strip_review_labels(option["post"], d) if unpublished else option["post"]
                    content = post_footer.render(option_post, "max", preview)
                    model_button = heading_button(f"Модель: {option['model']}")
                    rows = [[{"type": "callback", "text": label, "payload": payload} for label, payload in row]
                            for row in comparison.approval_rows(did, n, index) + analysis_rows]
                    resp = await self._send({"user_id": approver}, content, photo, workspace_button + model_button + rows + inbox,
                                            silent=silent, video=video, media=media, preflight=require_access)
                    sent_mid = _mid(resp)
                    if resume:
                        self._save_approval_delivery(did, n, approver, index, sent_mid)
                    delivered_mids[index] = sent_mid
            except Exception:
                if not resume:
                    for sent_mid in delivered_mids.values():
                        self._queue_ui_cleanup("delete_review", sent_mid, approver)
                raise
            if not delivered_mids:
                raise RuntimeError("Нет доступных вариантов для согласования")
            await self._record_draft_delivery(delivered_mids, approver, did, n)
            return
        post = post_footer.render(post, "max", preview)
        buttons = [[{"type": "callback", "text": label, "payload": payload}
                    for label, payload in row] for row in core.approval_rows(did, n) + analysis_rows]
        saved_mid = await self._approval_delivery_mid(did, n, approver, -1) if resume else None
        if saved_mid:
            await self._record_draft_delivery({-1: saved_mid}, approver, did, n)
            return
        resp = await self._send({"user_id": approver}, post, photo, workspace_button + buttons + inbox,
                                silent=silent, video=video, media=media, preflight=require_access)
        sent_mid = _mid(resp)
        await self._record_draft_delivery({-1: sent_mid}, approver, did, n)

    async def publish(self, photo, post, video=None, media=None):
        if str(self.channel).startswith("user:"):
            target = {"user_id": self.channel.split(":", 1)[1]}  # в личку
        else:
            target = {"chat_id": self.channel}  # группа или канал
        await self._send(target, post, photo, video=video, media=media, admin_menu=False)

    async def notify(self, user_id, text):
        if rows := core.input_rows(self, user_id):
            return await self.send_menu(user_id, text, rows)
        return await self._send({"user_id": user_id}, text)

    async def send_notice_menu(self, user_id, text, rows, *, global_menu=False):
        # Notices created before on_callback still participate in single-menu cleanup.
        token = _NAV.set({"uid": str(user_id), "sent_menu": False, "global_menu": global_menu})
        try:
            return await self.send_menu(user_id, text, rows)
        finally:
            _NAV.reset(token)

    def _menu_location(self, uid, mid):
        current = spaces.CURRENT.get()
        scopes = [current]
        if spaces.global_admin(uid):
            scopes.extend(space for space in [None, *spaces.OPEN.values()] if space is not current)
        for space in scopes:
            with spaces.enter(space):
                keys = (str(uid),) if space else (str(uid), f"review-inbox:{uid}")
                for key in keys:
                    if self._ui(key)["menu"] == mid:
                        return space, key
        return None

    def _release_menu_location(self, uid, mid, location):
        if location is None:
            return
        space, key = location
        if space and spaces.OPEN.get(space.id) is not space:
            return
        with spaces.enter(space):
            if self._ui(key)["menu"] == mid:
                self._ui_set(key, menu=None)
            if (self._ui(uid)["btn"] or {}).get("mid") == mid:
                self._ui_set(uid, btn=None)
            self._cancel_menu_cleanup(mid)

    @staticmethod
    def _cancel_menu_cleanup(mid):
        core.db.execute("DELETE FROM max_ui_cleanup WHERE mid=? AND op IN ('delete','strip_admin')", (mid,))
        core.db.commit()

    def _menu_edit_body(self, uid, text, buttons, with_admin):
        rows = list(buttons)
        if with_admin and not any(spaces.payload(button) == "m:admin" for row in rows for button in row):
            payload = "w:0:m:admin" if spaces.global_admin(uid) else "m:admin"
            rows.append([{"type": "callback", "text": "⚙️ Меню админа", "payload": payload}])
        keyboard = spaces.namespace(rows, getattr(self, "workspace_id", None))
        body = {"text": text, "attachments": [{"type": "inline_keyboard", "payload": {"buttons": keyboard}}]}
        if isinstance(text, post_footer.LinkedPost):
            body["format"] = "html"
        return body

    async def _edit_menu_message(self, mid, body, preflight):
        lock = self._send_locks.setdefault("message:" + str(mid), asyncio.Lock())
        async with lock:
            return await self.call("PUT", "/messages", params={"message_id": mid}, json=body, _preflight=preflight)

    async def _edit_navigation_menu(self, uid, mid, text, buttons, with_admin, preflight):
        lock = self._send_locks.setdefault(str(uid), asyncio.Lock())
        async with lock:
            location = self._menu_location(uid, mid)
            if location is None:
                return None
            body = self._menu_edit_body(uid, text, buttons, with_admin)
            try:
                await self._edit_menu_message(mid, body, preflight)
            except MaxOperationRejected:
                return None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (400, 403, 404, 405):
                    return None  # MAX rejected the edit. The existing send path can deliver the screen.
                raise
            previous = self._ui(uid)["btn"]
            self._release_menu_location(uid, mid, location)
            self._cancel_menu_cleanup(mid)
            if with_admin:
                self._ui_set(uid, btn={"mid": mid})
                if previous and previous.get("mid") and previous["mid"] != mid:
                    await self._strip_admin_button(previous)
            return {"message": {"body": {"mid": mid}}}

    async def _retire_review_menus(self, uid, candidates, current, deleted):
        for stale in candidates:
            if stale == current or stale in deleted:
                continue
            deleted.add(stale)
            if not await self._delete(stale, uid):
                try:
                    await self._edit_menu_message(stale, {"text": "Список открыт в другом сообщении.",
                                                          "attachments": []}, None)
                except Exception:
                    log.warning("MAX не позволил убрать старый экран очереди", exc_info=True)

    async def _show_review_menu(self, uid, text, buttons, nav, silent, preflight):
        menu_key = f"review-inbox:{uid}"
        source = nav.get("review_source_menu")
        body = self._menu_edit_body(uid, text, buttons, with_admin=True)
        lock = self._send_locks.setdefault(str(uid), asyncio.Lock())
        async with lock:
            current = self._ui(menu_key)["menu"]
            location = self._menu_location(uid, source) if source else None
            from_menu = location is not None and location[1] == str(uid)
            order = (source, current) if from_menu else (current, source)
            candidates = dict.fromkeys(mid for mid in order if mid)
            deleted = nav.setdefault("deleted_menus", set())
            for mid in candidates:
                try:
                    await self._edit_menu_message(mid, body, preflight)
                except MaxOperationRejected:
                    continue
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (400, 403, 405):
                        continue
                    if exc.response.status_code != 404:
                        raise
                    self._forget_deleted_ui(mid, uid)
                    if mid == current:
                        self._ui_set(menu_key, menu=None)
                    deleted.add(mid)
                    continue
                previous = self._ui(uid)
                if from_menu and source == mid:
                    self._release_menu_location(uid, mid, location)
                self._ui_set(menu_key, menu=mid)
                self._ui_set(uid, menu=None if previous["menu"] == mid else ..., btn={"mid": mid})
                self._cancel_menu_cleanup(mid)
                old_button = previous["btn"]
                if old_button and old_button.get("mid") and old_button["mid"] not in candidates:
                    await self._strip_admin_button(old_button)
                nav["sent_menu"] = True
                await self._retire_review_menus(uid, candidates, mid, deleted)
                return {"message": {"body": {"mid": mid}}}
            response = await self._send_inner({"user_id": uid}, text, buttons=buttons, silent=silent, preflight=preflight)
            if mid := _mid(response):
                self._ui_set(menu_key, menu=mid)
                nav["sent_menu"] = True
                await self._retire_review_menus(uid, candidates, mid, deleted)
            return response

    @staticmethod
    def _menu_title(nav, text):
        if spaces.INSTALLED:
            if (nav and nav.get("global_menu")) or (not spaces.active_id() and
                    (spaces.management_only() or text.startswith(("Управление ботом", "Пространство:")))):
                titled = text
            else:
                name = spaces.CURRENT.get().name if spaces.active_id() else spaces.root().name
                titled = f"Пространство: {name}\n\n{text}"
            if len(titled.encode("utf-16-le")) // 2 <= 4000:
                text = titled
        return text

    @staticmethod
    def _screen_buttons(rows):
        buttons = None
        if rows:
            screen = secrets.token_urlsafe(6)
            buttons = [[{"type": "callback", "text": t,
                         "payload": f"{p}:{screen}" if (action := max_actions.SCREEN_ACTION.fullmatch(p)) and not action[2] else p}
                        for t, p in row] for row in rows]
        return buttons

    async def _track_menu(self, user_id, nav, resp):
        old, new = self._ui(user_id)["menu"], _mid(resp)
        nav["sent_menu"] = True
        if not new:
            return resp
        self._ui_set(user_id, menu=new)
        deleted = nav.setdefault("deleted_menus", set())
        if old and old != new:
            deleted.add(old)
            await self._delete(old, user_id)
        if spaces.global_admin(user_id) and not nav.get("keep_team_menu"):
            current = spaces.CURRENT.get()
            for space in [None, *spaces.OPEN.values()]:
                if space is current or (space and spaces.OPEN.get(space.id) is not space):
                    continue
                with spaces.handling(space) if space else spaces.enter(None):
                    stale = self._ui(user_id)["menu"]
                    if stale and stale != new and stale not in deleted:
                        deleted.add(stale)
                        await self._delete(stale, user_id)
        return resp

    async def send_menu(self, user_id, text, rows, silent=False, preflight=None):
        if preflight is not None:
            preflight()
        nav = _NAV.get()
        text = self._menu_title(nav, text)
        buttons = self._screen_buttons(rows)
        if nav is None or str(nav["uid"]) != str(user_id):  # рассылка (напоминания и т. п.): обычное сообщение
            return await self._send({"user_id": user_id}, text, None, buttons, silent=silent, preflight=preflight)
        if nav.get("inline_mid") and buttons and preflight is None:
            if await self._strip_admin_button({"mid": nav["inline_mid"]}, replacement=buttons):
                nav["sent_menu"] = True
                return {"message": {"body": {"mid": nav["inline_mid"]}}}
            if nav.get("media_panel"):
                raise RuntimeError("Не удалось обновить кнопки под постом. Откройте карточку через «На проверке».")
            # Если сервис не разрешил правку, оставляем доступное отдельное меню.
        # Шаг меню: прошлое меню этого человека удаляется — остаётся одно. Кнопка «Меню админа» есть на всех
        # экранах, кроме самой главной страницы меню админа (там она не нужна, а на остальных — путь назад).
        if nav.get("review_inbox") and buttons:
            return await self._show_review_menu(user_id, text, buttons, nav, silent, preflight)
        main = bool(rows) and rows == core.menu_for(self, user_id)
        resp = None
        source = nav.get("menu_source")
        if source and buttons and not any(
            spaces.payload(button).startswith("d:") and spaces.payload(button).split(":")[1] in self.CONFIRM_ACTIONS
            for row in buttons for button in row
        ):
            resp = await self._edit_navigation_menu(user_id, source, text, buttons, not main, preflight)
        if resp is None:
            resp = await self._send({"user_id": user_id}, text, None, buttons, silent=silent, admin_menu=not main, preflight=preflight)
        return await self._track_menu(user_id, nav, resp)

    # --- входящие ---
    async def run(self):
        healthcheck.reset()
        queue = spaces.queue_db()
        saved = queue.execute("SELECT marker FROM max_poll_cursor WHERE token_hash=?", (self._rate_token,)).fetchone()
        marker = saved[0] if saved else None
        types = ",".join(("message_created", "message_callback", "bot_started", *channels.MAX_EVENTS))
        while True:
            try:
                started = time.monotonic()
                params = {"timeout": 30, "limit": 100, "types": types}
                if marker is not None:
                    params["marker"] = marker
                data = await self.call("GET", "/updates", params=params)
                # MAX считает события подтверждёнными при следующем запросе с marker.
                # Callback/text/media сначала фиксируются в max_actions в порядке MAX;
                # media затем idempotently переносится в max_inbox после выбора workspace.
                # Ошибка любой durable-записи не подтверждает пакет.
                batch = []
                for update in data.get("updates", []):
                    channels.max_event(update)
                    if update.get("update_type") in channels.MAX_EVENTS:
                        continue
                    if self._durable_user_update(update):
                        # Preserve MAX order before acknowledging the batch. These calls only
                        # persist events; expensive work happens later in durable workers.
                        await self._handle_limited(update)
                    else:
                        batch.append(asyncio.create_task(core._guard(self._handle_limited(update))))
                self._tasks.update(batch)
                try:
                    if batch:
                        await asyncio.gather(*batch)
                finally:
                    self._tasks.difference_update(batch)
                next_marker = data.get("marker")
                if next_marker is not None and next_marker != marker:
                    # A crash before this commit can replay the batch. Event keys deduplicate it.
                    try:
                        queue.execute("INSERT OR REPLACE INTO max_poll_cursor(token_hash,marker) VALUES(?,?)",
                                      (self._rate_token, next_marker))
                        queue.commit()
                    except Exception:
                        queue.rollback()
                        raise
                    marker = next_marker
                healthcheck.record_poll()
                if core.SHUTTING_DOWN:
                    return
                # MAX specifies at least 300 ms between polling requests. A fast
                # empty response must not turn long polling into a busy loop.
                delay = 0.3 - (time.monotonic() - started)
                if delay > 0:
                    await asyncio.sleep(delay)
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if code in (401, 403):  # неверный/просроченный токен: не долбим API каждые 3 секунды
                    log.error("MAX отклонил токен (%s): проверьте MAX_TOKEN. Повтор через 5 минут.", code)
                    await asyncio.sleep(300)
                elif 400 <= code < 500:
                    log.error("MAX вернул %s: %s. Повтор через 30 с.", code, e.response.text[:200])
                    await asyncio.sleep(30)
                else:
                    log.exception("polling error")
                    await asyncio.sleep(3)
            except Exception:
                log.exception("polling error")
                await asyncio.sleep(3)

    @staticmethod
    def _durable_user_update(update):
        return (max_queue.is_material(update)
                or update.get("update_type") == "message_callback"
                or bool(((update.get("message") or {}).get("body") or {}).get("text")))

    async def _handle_limited(self, update):
        async with self._processing:
            if os.getenv("MAX_LOG_UPDATES") == "1":
                message = update.get("message") or {}
                body = message.get("body") or {}
                callback = update.get("callback") or {}
                sender = message.get("sender") or callback.get("user") or update.get("user") or {}
                log.info("MAX update type=%s has_user=%s has_text=%s attachments=%s",
                         update.get("update_type"), bool(sender.get("user_id")), bool(body.get("text")),
                         [a.get("type") for a in (body.get("attachments") or [])])
            if max_queue.is_material(update):
                # Material must observe preceding workspace/navigation callbacks from the
                # same user before choosing _space. Persist it in the same per-user queue
                # first, then transfer to max_inbox after routing is resolved.
                max_actions.enqueue({**update, "_route_on_process": True, "_material_to_inbox": True})
            elif update.get("update_type") == "message_callback" or ((update.get("message") or {}).get("body") or {}).get("text"):
                # Текст маршрутизируем после предыдущих команд этого человека:
                # нажатие «Править» могло ещё не успеть открыть ожидание ввода.
                max_actions.enqueue({**update, "_route_on_process": True})
            else:
                await self.handle(update)

    async def handle(self, u: dict):
        try:
            if u.get("update_type") == "bot_started" and not u.get("_routed"):
                contacts.remember(u.get("user") or {}, u.get("timestamp"))
            if await spaces.route_update(self, u):
                return
            kind = u.get("update_type")
            if kind == "bot_started":
                uid = u["user"]["user_id"]
                spaces.clear_review_confirmation(uid)
                if spaces.in_management_only():
                    if core.is_global_admin(self, uid):
                        await self.send_notice_menu(uid, "Управление ботом", core.menu_for(self, uid))
                    else:
                        unassigned.remember(self, u["user"])
                        await self.notify(uid, self.WORKSPACE_REQUIRED)
                    return
                if await self._stranger(uid, u["user"].get("name") or u["user"].get("first_name"),
                                        u["user"].get("username")):
                    return
                if core.is_admin(self, uid):
                    title = "Управление ботом" if spaces.INSTALLED and core.is_global_admin(self, uid) else "Меню администратора"
                    await self.send_notice_menu(uid, title, core.menu_for(self, uid))
                elif spaces.only_global_admins() and len(spaces.submission_teams(uid)) > 1:
                    await self.send_notice_menu(uid, *spaces.submission_menu(uid), global_menu=True)
                elif not core.quiet(self, uid):
                    await self.notify(uid, self.HELLO)
            elif kind == "message_created":
                await self.on_message(u["message"])
            elif kind == "message_callback":
                await self.on_callback({**u["callback"], "message": u.get("message")})
        except Exception:
            log.exception("handle failed")
            raise  # постоянная очередь должна увидеть ошибку, а не пометить команду выполненной

    HELLO = ("Привет! Пришлите фото или короткое видео вашей работы с кратким описанием в подписи — "
             "я подготовлю пост и передам его администратору на проверку и публикацию.")
    WORKSPACE_REQUIRED = "Откройте рабочее пространство или попросите администратора добавить вас в команду."

    async def _stranger(self, uid, name, username=None) -> bool:
        """Человека нет в списках: тихо передаём заявку администраторам. True = обработано."""
        if self.allowed is None or str(uid) in self.allowed:
            return False
        asked = await core.unknown_user(self, uid, name or str(uid), username)
        if not core.quiet(self, uid):
            await self.notify(uid, "Заявка на доступ отправлена администратору 🙏" if asked
                              else "У вас нет доступа к этому боту.")
        return True

    async def _receive_media_edit(self, uid, waiting, media_atts, source_key):
        if core.SHUTTING_DOWN:
            if source_key:
                raise RuntimeError("Бот перезапускается; вложения сохранены в очереди")
            return await self.notify(uid, "Бот перезапускается. Пришлите вложения через минуту.")
        await core._guard(review_media.receive(self, uid, waiting, media_atts, source_key))

    async def _receive_text(self, uid, body, quiet):
        if body.get("text"):
            self._clear_confirmation(uid)
            text = body["text"].strip()
            command = text.split(maxsplit=1)[0].split("@")[0].lower() if text else ""
            token = _NAV.set({"uid": str(uid), "sent_menu": False,
                              "global_menu": (spaces.global_admin(uid) and not spaces.active_id()
                                              or command == "/team" and spaces.only_global_admins()),
                              "keep_team_menu": command == "/status"})
            try:
                if await core.on_text(self, uid, body["text"]):
                    return
                if core.is_member(self, uid):
                    rows = core.menu_for(self, uid)
                    return await self.send_menu(uid, "Меню администратора:" if rows else core.SUBMISSION_HELP, rows)
            finally:
                _NAV.reset(token)
        return None if quiet else await self.notify(uid, "Пришлите, пожалуйста, фото или видео с описанием в подписи 📷")

    async def _submission_progress(self, uid, source_key):
        if core.confirm_mode() == "off":
            return None
        if source_key:
            row = spaces.queue_db().execute("SELECT attempts FROM max_inbox WHERE event_key=?", (source_key,)).fetchone()
            if row and row["attempts"] > 1:
                return None
        progress_mid = None
        try:
            progress_mid = _mid(await self.notify(uid, "Принято, готовлю пост…"))
            if progress_mid:
                # Crash safety: штатный путь удалит сообщение сразу, а после аварии
                # оно всё равно исчезнет позднее через durable UI cleanup.
                self._queue_ui_cleanup("delete", progress_mid, uid, delay=1800)
        except Exception:
            log.warning("не удалось показать служебное сообщение о начале обработки", exc_info=True)
        return progress_mid

    async def _submit_media(self, uid, name, caption, media_atts, source_key):
        source_opts = {"source_key": source_key} if source_key else {}
        if len(media_atts) > 1:
            items, total = [], 0
            for index, att in enumerate(media_atts):
                limit = core.MAX_VIDEO_INPUT_BYTES if att["type"] == "video" else core.MAX_PHOTO_BYTES
                data = await max_queue.download(self, att, min(limit, core.MAX_ALBUM_BYTES - total), att["type"], source_key, index)
                total += len(data)
                items.append({"type": att["type"], "data": data})
            await core.submit_album(self, str(uid), name, caption, items, **source_opts)
        elif media_atts[0]["type"] == "video":
            data = await max_queue.download(self, media_atts[0], core.MAX_VIDEO_INPUT_BYTES, "video", source_key, 0)
            await core.submit(self, str(uid), name, caption, data, kind="video", filename="video.mp4", **source_opts)
        else:
            data = await max_queue.download(self, media_atts[0], core.MAX_PHOTO_BYTES, "image", source_key, 0)
            await core.submit(self, str(uid), name, caption, data, **source_opts)

    async def _confirm_submission(self, uid):
        try:
            if spaces.INSTALLED:
                sid = spaces.active_id()
                name = spaces.CURRENT.get().name if sid else spaces.root().name
                await self.notify(uid, f"✅ Передано на проверку. Команда «{name}».")
            else:
                await self.notify(uid, "✅ Передано администратору на проверку.")
        except Exception:
            log.warning("не удалось подтвердить отправителю приём материала", exc_info=True)

    async def _receive_material(self, uid, name, m, media_atts, source_key, quiet):
        body = m["body"]
        if len(media_atts) > core.MAX_ALBUM_ITEMS:
            return await self.notify(uid, f"В одном посте можно отправить до {core.MAX_ALBUM_ITEMS} фото и видео. Разделите материалы.")
        if core.SHUTTING_DOWN:
            if source_key:
                raise RuntimeError("Бот перезапускается; материал сохранён в очереди")
            return await self.notify(uid, "🔄 Бот перезапускается. Пришлите материал через минуту.")
        caption_ok = core.caption_ok(body.get("text"))
        if any(a["type"] == "video" for a in media_atts):
            version = m.get("_video_consent", "") if source_key else video_analysis.auto_version()
            caption_ok = video_analysis.accept_video(caption_ok, source_key, version)
        if not caption_ok:
            return await self.notify(uid, core.CAPTION_ASK)
        progress_mid = None if quiet else await self._submission_progress(uid, source_key)
        try:
            await self._submit_media(uid, name, body.get("text") or "", media_atts, source_key)
            if not quiet and core.confirm_mode() != "off" and not core.is_admin(self, uid):
                await self._confirm_submission(uid)
            if progress_mid:
                await self._delete(progress_mid, uid)
        except core.RateLimited:
            if progress_mid:
                await self._delete(progress_mid, uid)
            if source_key:
                raise
            log.warning("лимит материалов: %s", uid)
            if not quiet:
                await self.notify(uid, "Слишком много материалов за час. Попробуйте позже.")
        except core.BadImage as e:  # файл не картинка: администраторов не тревожим
            if progress_mid:
                await self._delete(progress_mid, uid)
            log.info("неподходящий материал от %s: %s", uid, e)
            await self.notify(uid, f"⚠️ {core.err(e)}. Материал не принят. Исправьте файл и отправьте весь набор заново.")
        except Exception as e:
            log.exception("submit failed")
            if progress_mid:
                await self._delete(progress_mid, uid)
            if source_key:
                raise  # очередь повторит временный сбой без повторного запроса сотруднику
            if quiet:  # сотруднику ничего не пишем, ошибка уходит администраторам
                await core.alert(self, f"⚠️ Не удалось обработать материал от {name}: {core.err(e)}")
            else:
                await self.notify(uid, "⚠️ Не получилось обработать материал. Попробуйте ещё раз позже.")

    async def on_message(self, m: dict, source_key=None):
        if (m.get("recipient") or {}).get("chat_type", "dialog") == "dialog":
            contacts.remember(m.get("sender") or {}, m.get("timestamp"))
        if await spaces.route_message(self, m, source_key):
            return
        if (m.get("recipient") or {}).get("chat_type", "dialog") != "dialog":
            return  # отвечаем только в личке
        sender = m.get("sender") or {}
        if not sender.get("user_id"):
            return
        uid = sender["user_id"]
        if spaces.in_management_only():
            unassigned.remember(self, sender)
        if m.get("_workspace_selection_required"):
            if spaces.only_global_admins() and spaces.submission_teams(uid):
                text, rows = spaces.submission_menu(uid)
                return await self.send_notice_menu(uid, text + "\nМатериал пока не отправлен. "
                                                   "После выбора пришлите его ещё раз.", rows, global_menu=True)
            return await self.notify(uid, "Прежнее пространство в архиве. Попросите администратора назначить рабочую команду.")
        body = m.get("body") or {}
        atts = body.get("attachments") or []
        media_atts = [a for a in atts if a.get("type") in ("image", "video")]
        if media_atts:
            waiting = m.get("_media_edit")
            if not spaces.INSTALLED or ("_space" not in m and source_key is None):
                waiting = waiting or core.WAITING_MEDIA.get((self.name, str(uid)))
            if waiting:
                return await self._receive_media_edit(uid, waiting, media_atts, source_key)
        if spaces.in_management_only() and (media_atts or not core.is_global_admin(self, uid)):
            rows = core.menu_for(self, uid) if core.is_global_admin(self, uid) else None
            return await self.send_menu(uid, self.WORKSPACE_REQUIRED, rows)
        quiet = core.quiet(self, uid)
        if await self._stranger(uid, sender.get("name") or sender.get("first_name"), sender.get("username")):
            return
        if source_key and await core.resume_submission(self, source_key) is not None:
            return  # готовый черновик уже есть: повтор события не создаёт ещё один
        if not media_atts:
            return await self._receive_text(uid, body, quiet)
        name = sender.get("name") or sender.get("first_name") or str(uid)
        return await self._receive_material(uid, name, m, media_atts, source_key, quiet)

    async def _download(self, att: dict, limit: int, what: str) -> bytes:
        started = time.monotonic()
        try:
            return await self._download_inner(att, limit, what)
        finally:
            log.info("timing stage=download kind=%s seconds=%.3f", what, time.monotonic() - started)

    async def _download_inner(self, att: dict, limit: int, what: str) -> bytes:
        """Скачивает вложение по ссылке из сообщения, не читая больше limit байт (защита памяти от огромных файлов)."""
        payload = att.get("payload") or {}
        links = [payload["url"]] if payload.get("url") else []
        if what == "video":
            # payload.url у видео не является прямой ссылкой на файл.
            # Официальный getVideoAttachmentDetails: GET /videos/{videoToken}.
            token = payload.get("token")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise RuntimeError("MAX не передал корректный токен видео")
            links = []
            for attempt in range(6):
                details = await self.call("GET", f"/videos/{token}")
                urls = details.get("urls") or {}
                links = list(dict.fromkeys(urls[k] for k in ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240", "mp4_144")
                                           if isinstance(urls.get(k), str) and urls[k]))
                if links:
                    break
                if attempt < 5:
                    await asyncio.sleep(1.5)
        if not links:
            raise RuntimeError(f"MAX не передал ссылку для скачивания {what}")
        # Keep time for a second rendition when the first CDN link stops responding.
        timeout = httpx.Timeout(300, connect=15, read=60) if len(links) > 1 else 300
        async with (asyncio.timeout(300),
                    httpx.AsyncClient(timeout=timeout, follow_redirects=what == "video", max_redirects=5) as client):
            for url in links[:-1]:
                try:
                    return await self._download_bytes(client, url, limit)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (404, 408, 410, 500, 502, 503, 504):
                        raise
                    log.info("MAX: вариант видео недоступен (HTTP %s), пробуем следующее качество", exc.response.status_code)
                except (core.BadImage, httpx.TimeoutException, httpx.ReadError) as exc:
                    log.info("MAX: вариант видео недоступен (%s), пробуем следующее качество", type(exc).__name__)
            return await self._download_bytes(client, links[-1], limit)

    @staticmethod
    async def _download_bytes(client, url, limit):
        async with client.stream("GET", url) as r:
            r.raise_for_status()
            length = r.headers.get("content-length", "")
            if length.isascii() and length.isdecimal() and int(length) > limit:
                raise core.BadImage(f"Файл больше {limit // 1024 // 1024} МБ")
            # Не копируем весь ролик из bytearray в bytes при завершении скачивания.
            buf = io.BytesIO()
            async for chunk in r.aiter_bytes():
                if buf.tell() + len(chunk) > limit:
                    raise core.BadImage(f"Файл больше {limit // 1024 // 1024} МБ")
                buf.write(chunk)
        return buf.getvalue()

    async def answer_callback(self, cb, *, notification="Работаю…"):
        uid = cb["user"]["user_id"]
        body = {"notification": notification} if notification else {}
        try:
            await self.call("POST", "/answers", params={"callback_id": cb["callback_id"]},
                            json=body, _rate_key=f"user:{uid}")
        except Exception:  # ответ на нажатие не критичен (например, он устарел)
            log.warning("callback answer failed", exc_info=True)
    async def reject_participant_callback(self, cb, text=None):
        uid = cb["user"]["user_id"]
        await self.answer_callback(cb)
        mid = ((cb.get("message") or {}).get("body") or {}).get("mid")
        if mid and not await self._strip_participant_menu(mid, uid):
            self._queue_ui_cleanup("strip_participant", mid, uid)
        if text is None:
            text = ("⛔ Меню доступно только администратору. " + core.SUBMISSION_HELP
                    if core.is_member(self, uid) else "⛔ У вас нет прав.")
        await self.notify(uid, text)

    async def _accept_callback(self, cb, uid, payload, pressed):
        if isinstance(payload, str) and payload.startswith("d:source:"):
            await self.answer_callback(cb, notification=None)
            return None
        if isinstance(payload, str) and payload and not core.is_admin(self, uid):
            await self.reject_participant_callback(cb)
            return None
        if isinstance(payload, str) and (hide := re.fullmatch(r"d:hide:([0-9]{1,19}):([0-9]{1,19})", payload)):
            await self.answer_callback(cb, notification=None)
            hidden_did, hidden_attempt = map(int, hide.groups())
            if max(hidden_did, hidden_attempt) <= 2**63 - 1:
                await self._hide_review(uid, hidden_did, hidden_attempt, pressed)
            return None
        original_payload = cb.get("_button_payload", payload)
        payload, key = max_actions.screen_action(uid, payload, pressed)
        if key:
            inserted = core.db.execute("INSERT OR IGNORE INTO command_results VALUES(?,?,?,?)",
                                       (key, "screen_action", "null", time.time())).rowcount
            core.db.commit()
            if not inserted:
                await self.answer_callback(cb, notification=None)
                return None
        await self.answer_callback(cb)
        if key and pressed:
            await self._hide_consumed_button(pressed, uid, original_payload)
        if not isinstance(payload, str):
            return None  # payload не обязателен в официальной схеме Callback
        return payload

    async def _consume_confirmation(self, uid, payload, review_inbox):
        expected_channels = None
        closure_snapshot = None
        if not review_inbox and not payload.startswith(("m:proleok:", "m:pdelok:")):
            dialog_state.PendingMap(core.db, "people_confirmation").pop((self.name, str(uid)), None)
        parts = payload.split(":")
        if len(parts) >= 2 and parts[0] == "d" and parts[1] in self.CONFIRM_ACTIONS:
            pending = self._confirmations().get((self.name, str(uid)), ())
            if len(parts) != 5 or payload not in pending:
                await self.notify(uid, "Это подтверждение больше не действует. Откройте пост и подтвердите действие заново.")
                return None
            if parts[1] in ("okyes", "okforce"):
                expected_channels = dialog_state.PendingMap(core.db, "confirmation_channels").get((self.name, str(uid)), {}).get(payload)
                if expected_channels is None:
                    self._clear_confirmation(uid)
                    await self.notify(uid, "Откройте новое подтверждение публикации: прежнее не содержит получателей.")
                    return None
            elif parts[1] == "pubcloseyes":
                closure_snapshot = dialog_state.PendingMap(core.db, "confirmation_channels").get((self.name, str(uid)), {}).get(payload)
            self._clear_confirmation(uid)  # consume before the first await/mutation
            payload = ":".join(parts[:4])
        elif not review_inbox:
            self._clear_confirmation(uid)  # cancellation or another menu supersedes the prompt
        return payload, expected_channels, closure_snapshot

    def _callback_navigation(self, uid, pressed, payload, review_inbox, model_menu, act):
        from services.menus import COMMON_RULE_ACTIONS, MANAGEMENT_ACTIONS

        global_menu = spaces.global_admin(uid) and not spaces.active_id() and (
            review_inbox or model_menu or act in MANAGEMENT_ACTIONS or act in COMMON_RULE_ACTIONS
        )
        ctx: dict[str, Any] = {
            "uid": str(uid), "sent_menu": False, "review_inbox": review_inbox, "global_menu": global_menu,
        }
        if pressed and review_inbox:
            # Page callbacks belong to menu screens. The bare shortcut is also sent under draft cards.
            if payload.startswith("m:pending:all:") or pressed == self._ui(uid)["menu"]:
                ctx["review_source_menu"] = pressed
        elif pressed and payload.startswith("m:"):
            ctx["menu_source"] = pressed
        parts = payload.split(":")
        if pressed and len(parts) == 4 and parts[0] == "d":
            ctx["media_panel"] = bool(review_media.PANEL_ACTION.fullmatch(parts[1]))
            if ctx["media_panel"] or parts[1] in ("redo", "change", "length", "back"):
                ctx["inline_mid"] = pressed
        return ctx

    async def _dispatch_callback(self, cb, uid, payload):
        if payload.startswith("m:"):  # кнопки меню
            text, rows = await core.on_menu(self, uid, payload)
            if cb.get("_draft_input_cancelled"):
                text += "\n\nВвод для поста в другой команде отменён. Черновик сохранён."
            await self.send_menu(uid, text, rows)
            return None
        _, action, did, attempt = payload.split(":")
        _, text = await core.on_action(self, uid, action, int(did), int(attempt))
        if text and (rows := core.input_rows(self, uid)):
            await self.send_menu(uid, text, rows)
            return None
        return text

    async def _retire_callback_menu(self, uid, payload, pressed, ctx):
        # Прошлый шаг не должен висеть. Пост на согласование (кнопки d:) не трогаем: удаляем только сообщения-меню.
        if pressed and pressed != ctx.get("deleted") and pressed not in ctx.get("deleted_menus", ()):
            tracked = self._ui(uid)["menu"]
            if payload.startswith("m:"):
                if not ctx["review_inbox"] and payload != "m:admin" and pressed != tracked:
                    await self._delete(pressed, uid)  # старое меню вне учёта (например, от прошлой версии бота)
            elif pressed == tracked and not ctx["sent_menu"]:
                await self._delete(pressed, uid)  # подтверждение или подменю закрыто нажатием без нового меню
                self._ui_set(uid, menu=None)

    async def on_callback(self, cb: dict):
        uid = cb["user"]["user_id"]
        pressed = ((cb.get("message") or {}).get("body") or {}).get("mid")
        payload = await self._accept_callback(cb, uid, cb.get("payload"), pressed)
        if payload is None:
            return
        review_inbox = spaces.is_review_inbox(payload)
        act = payload.split(":", 2)[1] if ":" in payload else ""
        model_menu = payload.startswith("m:") and comparison.is_menu_action(act)
        if payload.startswith("d:"):
            spaces.clear_review_confirmation(uid)
        if not review_inbox and not model_menu:
            comparison.picker_state().pop((self.name, str(uid)), None)
        confirmation = await self._consume_confirmation(uid, payload, review_inbox)
        if confirmation is None:
            return
        payload, expected_channels, closure_snapshot = confirmation
        ctx = self._callback_navigation(uid, pressed, payload, review_inbox, model_menu, act)
        token = _NAV.set(ctx)
        channel_token = publication.EXPECTED_CHANNELS.set(expected_channels)
        closure_token = publication.CLOSURE_SNAPSHOT.set(closure_snapshot)
        try:
            if pressed and pressed == self._ui(uid)["menu"] and payload.startswith("d:") and not ctx.get("inline_mid"):
                await self._delete(pressed, uid)
                self._ui_set(uid, menu=None)
                ctx["deleted"] = pressed
            text = await self._dispatch_callback(cb, uid, payload)
        except Exception as e:
            log.exception("callback failed")
            text = f"⚠️ Ошибка: {core.err(e)}"
            ok = False
        else:
            ok = True
        finally:
            _NAV.reset(token)
            publication.EXPECTED_CHANNELS.reset(channel_token)
            publication.CLOSURE_SNAPSHOT.reset(closure_token)
        if text:
            await self.notify(uid, text)
        if ok:
            await self._retire_callback_menu(uid, payload, pressed, ctx)
