"""Приём материалов и доставка на согласование."""
import json
import os
import time
from pathlib import Path

import comparison
import core
import ops
import resources
import spaces
from services import video_analysis
from services.media import discard_media, prepare_attachment


async def _check_rate(adapter: core.Adapter, author_id: str, author_name: str, source_key=None):
    """Защита бюджета: не больше RATE_LIMIT_PER_HOUR материалов в час от участника.
    Администраторы без лимита; повтор обработки одного материала не расходует лимит повторно.
    """
    if str(author_id) in adapter.approvers:
        return
    if source_key:
        if core.db.execute("SELECT 1 FROM rate_events WHERE source_key=?", (source_key,)).fetchone():
            return  # локальная идемпотентная запись переживает сбой между двумя SQLite
        row = spaces.queue_db().execute("SELECT rate_counted FROM max_inbox WHERE event_key=?", (source_key,)).fetchone()
        if row and row[0]:
            return  # совместимость с материалами, учтёнными до журнала rate_events
    limit = int(core.env("RATE_LIMIT_PER_HOUR", "20"))
    key, now = f"{adapter.name}:{author_id}", time.time()
    core.db.execute("DELETE FROM rate_events WHERE created<?", (now - core.RATE_EVENT_TTL,))
    used = core.db.execute("SELECT COUNT(*) FROM rate_events WHERE platform=? AND uid=? AND created>=?",
                           (adapter.name, str(author_id), now - 3600)).fetchone()[0]
    if used >= limit:
        core.db.commit()
        if now - core._RL_ALERT.get(key, 0) > 3600:  # администраторам пишем не чаще раза в час
            core._RL_ALERT[key] = now
            await core.alert(adapter, f"⚠️ {author_name} отправил больше {limit} фото за час. Новые фото игнорируются.")
        raise core.RateLimited(key)
    core.db.execute("INSERT INTO rate_events(platform,uid,created,source_key) VALUES(?,?,?,?)",
                    (adapter.name, str(author_id), now, source_key))
    core.db.commit()
    if source_key:
        queue = spaces.queue_db()
        queue.execute("UPDATE max_inbox SET rate_counted=1 WHERE event_key=?", (source_key,))
        queue.commit()


def _approval_adapter(d: dict, fallback: core.Adapter) -> core.Adapter:
    """Адаптер доставки черновика: APPROVAL_PLATFORM (если задан), иначе — мессенджер автора."""
    approval = core.ADAPTERS.get(os.getenv("APPROVAL_PLATFORM") or d["platform"])
    if (approval is not None and approval.publish_only) or (approval is None and d["platform"] == "tg"):
        # Сохраняем доступ к старым черновикам из Telegram после перехода в MAX.
        approval = core.ADAPTERS.get("max")
    return approval or fallback


async def _send_draft(d: dict, did: int, post: str, fallback: core.Adapter,
                      actor: str | None = None) -> tuple[int, Exception | None]:
    """Сразу доставляем черновик действующим администраторам пространства."""
    approval = core._approval_adapter(d, fallback)
    sent, last = 0, None
    failed = []
    recipients = core.draft_recipients(d, approval)
    if actor and core.can_manage_draft(approval, actor, d) and actor not in recipients:
        recipients.append(actor)
    for a in recipients:
        current = core.get(did)
        if not current or not core.can_manage_draft(approval, a, current):
            core.log.info("доставка черновика %s получателю %s пропущена: права изменились", did, a)
            continue
        try:
            kw = {}
            if getattr(approval, "supports_approval_resume", False):
                kw["resume"] = True
            await approval.send_for_approval(a, did, d["photo"], post, **kw, **core.media_kw(d))
            sent += 1
        except Exception as e:
            last = e
            failed.append(a)
            core.log.warning("не удалось доставить черновик %s получателю %s: %s", did, a, e)
    if sent:  # от этого момента считаем, сколько черновик ждёт согласования
        core._set(did, last_sent=time.time(), reminded=0)
        # A successful recipient must not hide a failed recipient. On total
        # failure leave retry/rollback to the caller, preserving revision semantics.
        for a in failed:
            if core.can_manage_draft(approval, a, core.get(did)):
                ops.enqueue(approval, a, did)
    return sent, last


async def submit(adapter: core.Adapter, author_id: str, author_name: str, text: str, photo_bytes: bytes,
                 kind: str = "photo", filename: str = "", source_key: str | None = None):
    """Сотрудник прислал фото + описание -> пост -> на согласование.
    Работа идёт в отдельной задаче под shield: при остановке бота main.serve дожидается её завершения
    (drain_inflight), а не обрывает на середине, когда фото уже принято, а черновика ещё нет."""
    return await core._guard(core._submit(adapter, author_id, author_name, text, photo_bytes, kind, filename, source_key))


async def resume_submission(adapter: core.Adapter, source_key: str | None):
    if not source_key:
        return None
    row = core.db.execute("SELECT * FROM drafts WHERE source_key=?", (source_key,)).fetchone()
    if not row:
        return None
    d = dict(row)
    if d["status"] == "pending" and not d["last_sent"]:
        sent, last = await core._send_draft(d, d["id"], d["post"], adapter)
        if not sent:
            raise RuntimeError(f"Не удалось отправить сохранённый черновик: {core.err(last)}")
    return d["id"]


async def _generate_once(source_key, *args, **kwargs):
    """Отделяем платный запрос от повторяемого сохранения черновика."""
    queue = spaces.queue_db()
    identity = (source_key, spaces.active_id())
    row = source_key and queue.execute(
        "SELECT generation FROM max_inbox WHERE event_key=? AND space_id=?", identity).fetchone()
    if not row:
        return await core.generate_options(*args, **kwargs)
    if row["generation"] == "sending":
        raise core.AmbiguousGeneration("Генерация прервалась. Проверьте расходы перед повтором.")
    if row["generation"]:
        saved = json.loads(row["generation"])
        return comparison.Options(saved) if isinstance(saved, list) else saved

    def checkpoint(expected, value):
        try:
            changed = queue.execute(
                """UPDATE max_inbox SET generation=? WHERE event_key=? AND space_id=?
                   AND generation=? AND state IN ('processing','pending')""", (value, *identity, expected))
            if changed.rowcount != 1:
                raise core.AmbiguousGeneration("Состояние материала изменилось. Проверьте очередь.")
            queue.commit()
        except BaseException:
            queue.rollback()
            raise

    checkpoint("", "sending")
    try:
        post = await core.generate_options(*args, **kwargs)
    except (core.AmbiguousGeneration, core.IncompleteGeneration, core.PermanentGeneration):
        raise  # Только явный ручной повтор может снять отметку.
    except Exception:
        checkpoint("sending", "")  # Временный отказ, например HTTP 429.
        raise
    # При отмене задачи или сбое записи остаётся sending. После перезапуска
    # неопределённый результат не приводит к автоматической повторной оплате.
    saved = post.options if isinstance(post, comparison.Options) else post
    checkpoint("sending", json.dumps(saved, ensure_ascii=False))
    return post


def _save_draft(adapter, author_id, author_name, text, preview, post, source_key, analyses, *, video="", media=None):
    selection = comparison.draft_selection(post)
    try:
        cur = core.db.execute(
            """INSERT INTO drafts(platform,author_id,author_name,source_text,photo,video,media,post,created,source_key,
                                  video_analysis,candidates,selected_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (adapter.name, author_id, author_name, text, preview, video, json.dumps(media or [], ensure_ascii=False),
             post, time.time(), source_key, analyses, selection["candidates"], selection["selected_model"]))
        core.db.commit()
        return cur.lastrowid
    except BaseException:
        core.db.rollback()
        raise


async def _submit(adapter: core.Adapter, author_id: str, author_name: str, text: str, photo_bytes: bytes,
                  kind: str = "photo", filename: str = "", source_key: str | None = None):
    if (existing := await core.resume_submission(adapter, source_key)) is not None:
        return existing
    if kind == "video":  # path — картинка из кадров (для нейросети и превью), vpath — само видео
        vpath, path = await resources.media(core.save_video, photo_bytes, filename, discard=discard_media)
    else:
        vpath, path = "", await resources.media(core.save_photo, photo_bytes, discard=discard_media)  # BadImage — файл не картинка
    files = [path, vpath] if vpath else [path]
    def rm():
        for filename in files:
            Path(filename).unlink(missing_ok=True)
    try:
        await core._check_rate(adapter, author_id, author_name, source_key)  # лимит считаем только за валидные файлы
        analyses, notes = await video_analysis.prepare([{"type": "video", "path": vpath}] if vpath else [], source_key)
        post = await _generate_once(source_key, path, text, video=bool(vpath), video_notes=notes)
        did = _save_draft(adapter, author_id, author_name, text, path, post, source_key, analyses, video=vpath)
    except BaseException:  # в том числе отмена при остановке: иначе файлы висят на диске навсегда
        rm()
        raise
    d = core.get(did)
    sent, last = await core._send_draft(d, did, post, adapter)
    if not sent:  # иначе черновик-сирота: в базе есть, никто не видел
        if source_key:  # очередь повторит доставку уже готового черновика
            raise RuntimeError(f"Не удалось доставить черновик получателям: {core.err(last)}")
        core.db.execute("DELETE FROM drafts WHERE id=?", (did,))
        core.db.commit()
        rm()
        raise RuntimeError(f"Не удалось доставить черновик получателям: {core.err(last)}")
    return did


async def submit_album(adapter: core.Adapter, author_id: str, author_name: str, text: str, items: list[dict],
                       source_key: str | None = None):
    if not 2 <= len(items) <= core.MAX_ALBUM_ITEMS:
        raise core.BadImage(f"В одном посте должно быть от 2 до {core.MAX_ALBUM_ITEMS} вложений")
    if sum(len(item["data"]) for item in items) > core.MAX_ALBUM_BYTES:
        raise core.BadImage("Общий размер альбома больше 100 МиБ")
    return await core._guard(core._submit_album(adapter, author_id, author_name, text, items, source_key))


async def _submit_album(adapter, author_id, author_name, text, items, source_key=None):
    if (existing := await core.resume_submission(adapter, source_key)) is not None:
        return existing
    media = []
    files: set[str] = set()
    did = None
    try:
        for item in items:
            attachment = await prepare_attachment(item)
            files.update((attachment["path"], attachment["preview"]))
            media.append(attachment)
        if sum(Path(i["path"]).stat().st_size for i in media) > core.MAX_ALBUM_BYTES:
            raise core.BadImage("После обработки общий размер альбома больше 100 МиБ")
        await core._check_rate(adapter, author_id, author_name, source_key)  # один альбом — один пост
        preview = await resources.media(core.album_preview, media, discard=discard_media)
        files.add(preview)
        analyses, notes = await video_analysis.prepare(media, source_key)
        post = await _generate_once(source_key, preview, text, media=media, video_notes=notes)
        did = _save_draft(adapter, author_id, author_name, text, preview, post, source_key, analyses, media=media)
        sent, last = await core._send_draft(core.get(did), did, post, adapter)
        if not sent:
            if source_key:
                raise RuntimeError(f"Не удалось доставить черновик получателям: {core.err(last)}")
            core.db.execute("DELETE FROM drafts WHERE id=?", (did,))
            core.db.commit()
            did = None
            raise RuntimeError(f"Не удалось доставить черновик получателям: {core.err(last)}")
        return did
    finally:
        if did is None:
            for path in files:
                core._unlink(path)
