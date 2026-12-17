"""Хранилище и очистка черновиков."""
import json
import time
from pathlib import Path

import core
import dialog_state
import spaces

TERMINAL_TEXT_TTL = 7 * 86400
QUEUE_HISTORY_TTL = 30 * 86400
CLEANUP_BATCH = 200


def get(did: int):
    r = core.db.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    return dict(r) if r else None


def _claim(did: int, src: str, dst: str) -> bool:
    """Атомарно меняет статус: защита от двойных нажатий и одновременных действий автора и администратора."""
    fields = "status=?"
    values: list[str | float] = [dst]
    if dst in ("deleted", "expired"):
        fields += ",closed_at=?,cleaned=0,video_analysis='{}'"
        values.append(time.time())
    cur = core.db.execute(f"UPDATE drafts SET {fields} WHERE id=? AND status=?", (*values, did, src))
    core.db.commit()
    return cur.rowcount == 1


def _set(did: int, *, commit=True, **f):
    if "status" in f:
        f.setdefault("cleaned", 0)
        if f["status"] in ("deleted", "expired"):
            f.setdefault("closed_at", time.time())
        if f["status"] == "published":
            f.setdefault("published_at", time.time())
    core.db.execute(f"UPDATE drafts SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), did))
    if commit:
        core.db.commit()


def _parse_marks(raw: str | None) -> dict[str, str]:
    """published_to: "tg" — опубликовано, "max?" — отправлено, но ответ потерялся (пост мог выйти)."""
    out: dict[str, str] = {}
    for x in (raw or "").split(","):
        x = x.strip()
        if not x:
            continue
        if x.endswith("?"):
            out[x[:-1]] = "unknown"
        else:
            out[x] = "done"
    return out


def _dump_marks(m: dict[str, str]) -> str:
    return ",".join(sorted(f"{k}?" if v == "unknown" else k for k, v in m.items()))


def _prune_throttles(now):
    for history, ttl in ((core._ALERT_LAST, int(core.env("ALERT_THROTTLE_SEC", "300"))),
                         (core._RL_ALERT, 3600)):
        for key, last in list(history.items()):
            if now - last > ttl:
                del history[key]


def _prune_history(now):
    cutoff = now - QUEUE_HISTORY_TTL
    tables = {row[0] for row in core.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    try:
        _prune_records(tables, now, cutoff)
        core.db.commit()
    except Exception:
        core.db.rollback()
        raise


def _prune_records(tables, now, cutoff):
    core.db.execute("DELETE FROM requests WHERE created<?", (now - core.REQ_TTL,))
    core.db.execute("DELETE FROM rate_events WHERE created<?", (now - core.RATE_EVENT_TTL,))
    if "max_actions" in tables:
        core.db.execute("""DELETE FROM command_results WHERE created<? AND NOT EXISTS (
            SELECT 1 FROM max_actions a WHERE a.event_key=command_results.event_key
            AND a.state IN ('pending','processing'))""", (cutoff,))
        core.db.execute("DELETE FROM max_actions WHERE state IN ('done','failed') AND created>0 AND created<?",
                        (cutoff,))
    else:
        core.db.execute("DELETE FROM command_results WHERE created<?", (cutoff,))
    core.db.execute("""DELETE FROM max_inbox WHERE state IN ('done','expired','quarantined')
                       AND cache_retry_at IS NULL AND created<?""", (cutoff,))
    if "max_handoff_notices" in tables:
        core.db.execute("""DELETE FROM max_handoff_notices WHERE id IN (
            SELECT id FROM max_handoff_notices WHERE state IN ('done','skipped','failed','unknown')
            AND COALESCE(closed_at,created)<? LIMIT ?)""", (cutoff, CLEANUP_BATCH))
        core.db.execute("""DELETE FROM max_handoff_failures WHERE event_key IN (
            SELECT f.event_key FROM max_handoff_failures f WHERE f.failed_at<? AND NOT EXISTS (
                SELECT 1 FROM max_handoff_notices n WHERE n.event_key=f.event_key)
            LIMIT ?)""", (cutoff, CLEANUP_BATCH))
    if "max_notices" in tables:
        # Old versions insert exactly three values into max_notices. Use the UI queue
        # for expiry so that rollback can still write to that table.
        core.db.execute("""INSERT OR IGNORE INTO max_ui_cleanup(op,mid,next_try,created)
                           SELECT 'forget_notice',mid,?,? FROM max_notices""", (now + QUEUE_HISTORY_TTL, now))
    if "max_approval_delivery" in tables:
        core.db.execute("""DELETE FROM max_approval_delivery
                           WHERE NOT EXISTS (
                               SELECT 1 FROM drafts d WHERE d.id=max_approval_delivery.did
                               AND d.attempts=max_approval_delivery.attempt
                               AND d.status IN ('pending','regenerating'))""")


def housekeeping() -> int:
    """Уборка: закрываем черновики без решения старше DRAFT_TTL_DAYS (статус expired, файлы удаляем),
    стираем оставшиеся файлы опубликованных/удалённых/просроченных постов и файлы-сироты (которых нет ни в одном черновике).
    Вызывается при старте и периодически (HOUSEKEEPING_SEC). Возвращает число закрытых черновиков."""
    import max_queue
    dialog_state.cleanup(core.db)
    now = time.time()
    if not spaces.active_id():
        max_queue.clean_due_cache(now)
    _prune_history(now)
    _prune_throttles(now)
    expired = 0
    ttl = int(core.env("DRAFT_TTL_DAYS", "7"))  # 0 — не закрывать
    if ttl > 0:
        for r in core.db.execute("SELECT * FROM drafts WHERE status='pending' AND "
                            "COALESCE(published_to,'')='' AND COALESCE(NULLIF(last_sent,0), created) < ? ORDER BY id LIMIT ?", (time.time() - ttl * 86400, CLEANUP_BATCH)).fetchall():
            for path in core.draft_files(dict(r)):
                core._unlink(path)
            core.clear_source_cache(dict(r), commit=False)
            core.db.execute("UPDATE drafts SET status='expired',closed_at=?,cleaned=0,video_analysis='{}' WHERE id=?", (time.time(), r["id"]))
            expired += 1
        core.db.commit()
        if expired:
            core.log.warning("Закрыто черновиков без решения (старше %s дн.): %s", ttl, expired)
    cutoff = time.time() - TERMINAL_TEXT_TTL
    rows = core.db.execute("SELECT * FROM drafts WHERE status IN ('published','deleted','expired') AND "
                           "(cleaned=0 OR (cleaned=1 AND COALESCE(NULLIF(closed_at,0),created)<?)) "
                           "ORDER BY id LIMIT ?", (cutoff, CLEANUP_BATCH)).fetchall()
    for row in rows:
        d = dict(row)
        for path in core.draft_files(d):
            core._unlink(path)
        core.clear_source_cache(d, commit=False)
        if (d["status"] == "published" or (d["status"] == "expired" and d.get("published_to"))
                or (d.get("closed_at") or d["created"] or 0) < cutoff):
            _scrub_terminal(d)
        else:
            core.db.execute("UPDATE drafts SET cleaned=1,photo='',video='',media='[]',video_analysis='{}' WHERE id=?", (d["id"],))
    core.db.commit()
    spaces.queue_db().commit()
    known = {p for r in core.db.execute("SELECT photo,video,media FROM drafts WHERE status IN ('pending','publishing','regenerating')") for p in core.draft_files(dict(r))}
    for folder in (core.PHOTOS, core.VIDEOS):
        for f in folder.glob("*"):  # файл моложе часа может принадлежать материалу, который сейчас обрабатывается
            try:
                if f.is_file() and str(f) not in known and time.time() - f.stat().st_mtime > 3600:
                    f.unlink(missing_ok=True)
                    core.log.info("удалён файл-сирота %s", f.name)
            except OSError:
                core.log.warning("не удалось проверить файл %s", f, exc_info=True)
    return expired


def cleanup_pending() -> bool:
    cutoff = time.time() - TERMINAL_TEXT_TTL
    if core.db.execute("SELECT 1 FROM drafts WHERE status IN ('published','deleted','expired') AND "
                       "(cleaned=0 OR (cleaned=1 AND COALESCE(NULLIF(closed_at,0),created)<?)) LIMIT 1", (cutoff,)).fetchone():
        return True
    ttl = int(core.env("DRAFT_TTL_DAYS", "7"))
    return ttl > 0 and core.db.execute("SELECT 1 FROM drafts WHERE status='pending' AND COALESCE(published_to,'')='' "
                                     "AND COALESCE(NULLIF(last_sent,0),created)<? LIMIT 1", (time.time() - ttl * 86400,)).fetchone() is not None


def _unlink(path):
    try:
        Path(path or "").unlink(missing_ok=True)
    except (OSError, IsADirectoryError):
        core.log.warning("не удалось удалить фото %s", path, exc_info=True)


def clear_source_cache(d, commit=True):
    for adapter in core.ADAPTERS.values():
        if forget := getattr(adapter, "forget_uploads", None):
            forget(core.draft_files(d))
    if core.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='max_button_cache'").fetchone():
        core.db.execute("DELETE FROM max_button_cache WHERE mid IN (SELECT mid FROM max_draft_ui WHERE did=?)", (d["id"],))
        if commit:
            core.db.commit()
    if d.get("source_key"):
        # The worker owns queued downloads, including retries after a disk error.
        # A late publication must not repeat that I/O or fail because of it.
        import max_queue
        if not spaces.queue_db().execute("SELECT 1 FROM max_inbox WHERE event_key=?", (d["source_key"],)).fetchone():
            max_queue.clear_cache(d["source_key"])


def scrub_published(d):
    _scrub_terminal(d)
    core.db.commit()
    spaces.queue_db().commit()


def _scrub_terminal(d):
    """Оставляем ID, источник, дату и конечный статус; содержимое завершённого поста больше не нужно."""
    core.db.execute("""UPDATE drafts SET author_id='',author_name='',source_text='',post='',
                  photo='',video='',media='[]',published_to='',publish_errors='{}',publication_channels='{}',publish_progress='{}',
                  publication_receipt='{}',post_length='',rejection_reason='',footer=NULL,candidates='[]',selected_model='',video_analysis='{}',
                  attempts=1,revision_seq=1,last_sent=0,reminded=0,expiry_warned=0,cleaned=2
                  WHERE id=? AND status IN ('published','deleted','expired')""", (d["id"],))
    if core.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='max_approval_delivery'").fetchone():
        core.db.execute("DELETE FROM max_approval_delivery WHERE did=?", (d["id"],))
    if d.get("source_key"):
        queue = spaces.queue_db()
        queue.execute("UPDATE max_inbox SET state='done',payload='',generation='',error='' WHERE event_key=?", (d["source_key"],))


def startup():
    """При старте: возвращаем «зависшие» после сбоя черновики в работу и убираем старое."""
    core.db.execute("UPDATE deferred SET lease_until=0 WHERE lease_until!=0")
    core.db.execute("UPDATE drafts SET publication_receipt='{}' WHERE status='published' AND publication_receipt!='{}'")
    # The actual closing date of legacy rows is unknown. Give remaining text
    # a full retention period from this first recovery, without guessing a date.
    core.db.execute("UPDATE drafts SET closed_at=? WHERE status IN ('deleted','expired') "
                    "AND COALESCE(closed_at,0)=0 AND cleaned!=2", (time.time(),))
    n = core.db.execute("UPDATE drafts SET status='pending' WHERE status IN ('publishing','regenerating')").rowcount
    core.db.commit()
    if n:
        core.log.warning("Восстановлено зависших черновиков: %s", n)
    core.LAST_EXPIRED = core.housekeeping()
    # Recover old author deliveries and incomplete recipient sets, without renewing
    # the retention period or reminders of already delivered administrator cards.
    for row in core.db.execute("SELECT * FROM drafts WHERE status='pending'").fetchall():
        d = dict(row)
        if d.get("source_key") and not d["last_sent"] and spaces.queue_db().execute(
                "SELECT 1 FROM max_inbox WHERE event_key=? AND space_id=? AND state IN ('pending','processing')",
                (d["source_key"], spaces.active_id())).fetchone():
            continue  # The material worker owns first delivery while its job is active.
        adapter = core._approval_adapter(d, None)
        if adapter is not None:
            options = json.loads(d.get("candidates") or "[]")
            required = {i for i, option in enumerate(options) if option.get("post")} if options else {-1}
            for uid in core.draft_recipients(d, adapter):
                if getattr(adapter, "supports_approval_resume", False):
                    delivered = {r[0] for r in core.db.execute(
                        "SELECT slot FROM max_approval_delivery WHERE did=? AND attempt=? AND uid=?",
                        (d["id"], d["attempts"], uid))}
                    if required and required <= delivered:
                        continue
                    # This journal is recorded only after the complete recipient
                    # delivery, including comparisons with an unshowable option.
                    if core.db.execute("""SELECT 1 FROM max_draft_ui u
                                          JOIN max_draft_recipient r ON r.mid=u.mid
                                          WHERE u.did=? AND u.attempt=? AND r.uid=? LIMIT 1""",
                                       (d["id"], d["attempts"], uid)).fetchone():
                        continue
                core.ops.enqueue(adapter, uid, d["id"])
