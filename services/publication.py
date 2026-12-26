"""Подтверждение и отправка в каналы."""
import copy
import json
import os
import time
from contextvars import ContextVar
from functools import partial

import comparison
import core
import post_footer
from tg import media_chat_id

EXPECTED_CHANNELS: ContextVar[dict | None] = ContextVar("confirmed_channels", default=None)
PROMPT_CHANNELS: ContextVar[dict | None] = ContextVar("prompt_channels", default=None)
CONFIRM_SNAPSHOT: ContextVar[dict | None] = ContextVar("publication_snapshot", default=None)
CHANNEL_NAMES = {"max": "MAX", "tg": "Telegram"}


async def _publish(adapter: core.Adapter, user_id, did: int, attempt: int, force: bool = False,
                   *, text_only: bool = False) -> tuple[bool, str]:
    return await core._guard(core._publish_safe(adapter, user_id, did, attempt, force, text_only=text_only))


def publication_channels(targets):
    return {target.name: str(getattr(target, "channel", "")) for target in targets}


def publication_targets(d, adapter):
    # Keep the original key for the first destination, including old drafts.
    # The saved map of keys to addresses pins the order across retries.
    result = []
    for sender in _platforms(d, adapter):
        channel = str(getattr(sender, "channel", ""))
        if "," not in channel:
            result.append(sender)
            continue
        for index, address in enumerate(dict.fromkeys(x.strip() for x in channel.split(",")), 1):
            target = copy.copy(sender)
            target.channel = address
            target.name = sender.name if index == 1 else f"{sender.name}_{index}"
            result.append(target)
    return result


def _platforms(d, adapter):
    if os.getenv("PUBLISH_TO_ALL") == "1":
        return list(core.ADAPTERS.values())
    source = core.ADAPTERS.get(d["platform"])
    targets = [source if source is not None and not source.publish_only else core._approval_adapter(d, adapter)]
    return [t for t in targets if t] + [a for a in core.ADAPTERS.values() if a.publish_only and a not in targets]


def _platform(key):
    return key.partition("_")[0]


def _label(key):
    platform, _, number = key.partition("_")
    return CHANNEL_NAMES.get(platform, platform) + (f" №{number}" if number else "")


def _recover_telegram_mark(marks, progress):
    changed = False
    for key, telegram in progress.items():
        if (_platform(key) == "tg" and marks.get(key) == "unknown" and telegram
                and telegram.get("media") and telegram.get("text")):
            marks[key] = "done"
            changed = True
    return changed


def text_pending(mark, progress):
    return mark == "unknown" and progress.get("media") and not (progress.get("text") or progress.get("text_started"))


def text_unknown(mark, progress):
    return mark == "unknown" and progress.get("media") and progress.get("text_started") and not progress.get("text")


def _saved_channels(d):
    return json.loads(d.get("publication_channels") or "{}")


def _remaining_channels(channels, marks):
    return [kind for kind in dict.fromkeys((*channels, *marks)) if marks.get(kind) != "done"]


def publication_complete(d, adapter, marks):
    channels = _saved_channels(d) or core.publication_channels(core.publication_targets(d, adapter))
    return bool(channels or marks) and not _remaining_channels(channels, marks)


def publication_snapshot(d):
    # Two consecutive timeouts can leave identical marks on the same channel.
    return {key: d.get(key) for key in ("published_to", "publication_channels", "publish_progress", "publish_seq")}


def _channel_summary(d, kind, mark, progress, destination_id, failed):
    name = _label(kind)
    pending = text_pending(mark, progress)
    uncertain = text_unknown(mark, progress)
    if mark == "done":
        status = "✅ опубликовано"
    elif pending:
        status = "⚠️ медиа опубликовано, текст не отправлен"
    elif uncertain:
        status = "❓ медиа опубликовано, результат отправки текста неизвестен"
    elif mark == "unknown":
        status = "❓ результат неизвестен"
    else:
        status = "❌ ошибка" if failed else "⏳ не отправлено"
    if _platform(kind) == "tg" and progress.get("media"):
        destination_id = progress.get("media_chat_id") or destination_id
    destination = f" (канал {destination_id})" if destination_id else ""
    line = f"{name} — {status}{destination}"
    if mark != "unknown" or pending:
        return line, None
    part = "текст" if uncertain else "пост"
    action = f"seen_{kind}_text" if _platform(kind) == "tg" and uncertain else f"seen_{kind}"
    return line, [(f"Проверил: {part} есть в {name}", f"d:{action}:{d['id']}:{d['attempts']}")]


def _telegram_resume_options(mark, progress, saved, configured, target, key):
    if not progress.get("media"):
        return False, False
    pinned_chat = media_chat_id(saved.get(key, ""), progress)
    blocked = mark != "done" and pinned_chat is None
    can_send = (text_pending(mark, progress) and pinned_chat is not None and saved.get(key) == configured.get(key)
                and getattr(target, "supports_publish_resume", False))
    return can_send, blocked


def publication_view(d, adapter, *, title=None):
    marks = core._parse_marks(d.get("published_to"))
    errors = json.loads(d.get("publish_errors") or "{}")
    progress = json.loads(d.get("publish_progress") or "{}")
    _recover_telegram_mark(marks, progress)
    lines = [title or f"Публикация поста №{d['id']}:"]
    rows = []
    targets = {target.name: target for target in core.publication_targets(d, adapter)}
    saved = _saved_channels(d)
    configured = core.publication_channels(targets.values())
    channels = saved or configured
    resumable = []
    telegram_resume_blocked = False
    for kind in dict.fromkeys((*channels, *marks, *errors)):
        mark = marks.get(kind)
        channel_progress = progress.get(kind) or {}
        line, confirmation = _channel_summary(d, kind, mark, channel_progress, channels.get(kind), kind in errors)
        lines.append(line)
        if not title and mark != "done" and kind in errors:
            lines.append(errors[kind][:min(180, 1200 // max(1, len(channels)))])
        if confirmation:
            rows.append(confirmation)
        if _platform(kind) == "tg":
            can_send, blocked = _telegram_resume_options(
                mark, channel_progress, saved, configured, targets.get(kind), kind)
            if can_send:
                resumable.append(kind)
            telegram_resume_blocked |= blocked
    if d["status"] != "pending" or title:
        return "\n".join(lines), []
    suffix = f"{d['id']}:{d['attempts']}"
    if resumable:
        rows.append([("Дослать текст", f"d:sendtext:{suffix}")])
    remaining = _remaining_channels(channels, marks)
    if not remaining and marks:
        rows.append([("Завершить без повторной отправки", f"d:pubfinish:{suffix}")])
    if remaining and marks:
        rows.append([("Закрыть незавершённую публикацию", f"d:pubclose:{suffix}")])
    if telegram_resume_blocked:
        lines.append("Числовой ID прежнего канала Telegram не сохранился. Автоматическая досылка недоступна.")
    elif ((not saved or configured == saved) and set(remaining) <= configured.keys()
          and set(remaining) != set(resumable)):
        rows.append([("🔁 Отправить в оставшиеся каналы", f"d:ok:{suffix}")])
    return "\n".join(lines), rows


async def prompt_publication(d, adapter, user_id):
    did, attempt = d["id"], d["attempts"]
    marks = core._parse_marks(d.get("published_to"))
    configured = core.publication_targets(d, adapter)
    channels = core.publication_channels(configured)
    if not marks:
        core._set(did, publication_channels=json.dumps(channels, ensure_ascii=False))
    targets = [_label(t.name) for t in configured if marks.get(t.name) != "done"]
    post = d["post"]
    if not marks and d.get("publish_progress") in (None, "", "{}"):
        post = comparison.strip_review_labels(post, d)
    preview = post[:200] + ("…" if len(post) > 200 else "")
    destination = "\n".join(f"{_label(name)}: {channel}" for name, channel in channels.items()
                            if marks.get(name) != "done")
    token = PROMPT_CHANNELS.set(channels)
    try:
        await adapter.send_menu(str(user_id),
                                f"Опубликовать пост №{did} в {', '.join(targets)}?\n{destination}\n\n«{preview}»",
                                [[("✅ Да, опубликовать", f"d:okyes:{did}:{attempt}")],
                                 [("↩️ Отмена", f"d:okno:{did}:{attempt}")]])
    finally:
        PROMPT_CHANNELS.reset(token)
    return False, ""


async def confirm_seen(d, adapter, user_id, action):
    did = d["id"]
    confirm_text = action.endswith("_text")
    target = action.removeprefix("seen_").removesuffix("_text")
    marks = core._parse_marks(d.get("published_to"))
    if marks.get(target) != "unknown":
        return False, "Для этого канала подтверждение не требуется."
    progress = json.loads(d.get("publish_progress") or "{}").get(target) or {}
    if text_pending(marks.get(target), progress):
        return False, "В этом канале опубликовано только медиа, а текст точно не отправлен. Завершите отправку текста."
    if _platform(target) == "tg" and confirm_text != bool(text_unknown(marks.get(target), progress)):
        return False, "Откройте свежий статус публикации и подтвердите именно текст, если он появился в Telegram."
    marks[target] = "done"
    core._set(did, published_to=core._dump_marks(marks))
    if publication_complete(d, adapter, marks):
        await core.finish_publication(d, adapter, user_id)
        return False, ""
    text, rows = core.publication_view(core.get(did), adapter)
    await adapter.send_menu(str(user_id), text, rows)
    return False, ""


async def finish_completed(d, adapter, user_id):
    marks = core._parse_marks(d.get("published_to"))
    recovered = _recover_telegram_mark(marks, json.loads(d.get("publish_progress") or "{}"))
    if not marks or not publication_complete(d, adapter, marks):
        return False, "Отправка ещё не завершена. Проверьте статус публикации."
    if not core._claim(d["id"], "pending", "publishing"):
        return False, core.BUSY
    if recovered:
        core._set(d["id"], published_to=core._dump_marks(marks))
    await core.finish_publication(d, adapter, user_id)
    return True, ""


async def finish_publication(d, adapter=None, user_id=None):
    snapshot = core.get(d["id"])
    core._set(d["id"], status="published")
    _scrub_publication(snapshot)
    await core._safe_notify(core.ADAPTERS.get(d["platform"]), d["author_id"], "✅ Ваш пост опубликован. Спасибо!")
    if adapter is not None:
        await _send_final_status(snapshot, adapter, user_id, f"✅ Пост №{d['id']} опубликован.")


def _scrub_publication(d):
    for path in core.draft_files(d):
        core._unlink(path)
    core.clear_source_cache(d)
    core.scrub_published(d)


async def _send_final_status(d, adapter, user_id, title):
    try:
        text, rows = core.publication_view(d, adapter, title=title)
        await adapter.send_menu(str(user_id), text, rows)
    except Exception:
        core.log.warning("не удалось отправить статус публикации", exc_info=True)


async def close_publication(d, adapter, user_id, *, confirm):
    marks = core._parse_marks(d.get("published_to"))
    _recover_telegram_mark(marks, json.loads(d.get("publish_progress") or "{}"))
    if not marks or publication_complete(d, adapter, marks):
        return False, "Закрыть можно только начатую и незавершённую публикацию."
    did, attempt = d["id"], d["attempts"]
    snapshot = publication_snapshot(d)
    if not confirm:
        text, _ = core.publication_view(d, adapter)
        token = CONFIRM_SNAPSHOT.set(snapshot)
        try:
            await adapter.send_menu(str(user_id), text + "\n\nЕсли прежний канал больше недоступен, можно закрыть публикацию. "
                                    "Бот прекратит отправку и удалит черновик. Уже отправленные сообщения останутся в каналах.",
                                    [[("Подтверждаю закрытие", f"d:pubcloseyes:{did}:{attempt}")],
                                     [("Отмена", f"d:pubstatus:{did}:{attempt}")]])
        finally:
            CONFIRM_SNAPSHOT.reset(token)
        return False, ""
    if CONFIRM_SNAPSHOT.get() != snapshot:
        return False, "Результат изменился или подтверждение устарело. Откройте статус публикации заново."
    if not core._claim(did, "pending", "expired"):
        return False, core.BUSY
    _scrub_publication(d)
    await _send_final_status(d, adapter, user_id, f"Публикация поста №{did} закрыта. Повторной отправки не будет.")
    return True, ""


async def _publish_safe(adapter: core.Adapter, user_id, did: int, attempt: int, force: bool = False,
                        *, text_only: bool = False) -> tuple[bool, str]:
    """Обёртка: непредвиденный сбой не должен оставить черновик навсегда в статусе «publishing»."""
    if not core.can_manage_draft(adapter, user_id, core.get(did)):
        return False, "⛔ У вас нет прав на этот пост."
    try:
        result = await core._publish_inner(adapter, user_id, did, attempt, force, text_only=text_only)
        d = core.get(did)
        if result[1] and d and (d.get("published_to") or d.get("publish_errors") != "{}"):
            try:
                text, rows = core.publication_view(d, adapter)
                await adapter.send_menu(str(user_id), text, rows)
            except Exception:
                core.log.warning("не удалось отправить статус публикации", exc_info=True)
        return result
    except Exception as e:
        core.log.exception("publish crashed")
        try:
            core.db.execute("UPDATE drafts SET status='pending' WHERE id=? AND status='publishing'", (did,))
            core.db.commit()
        except Exception:
            core.log.exception("не удалось вернуть черновик в работу")
        return False, (f"⚠️ Сбой при публикации: {core.err(e)}. Проверьте канал, прежде чем нажимать ✅ снова "
                       "(пометки о публикации сохранены, дубль не выйдет без подтверждения).")


def _channel_problem(channels, saved, marks, progress, telegrams, *, text_only):
    if text_only:
        if not any(_platform(k) == "tg" and text_pending(marks.get(k), v) for k, v in progress.items()):
            return "Досылка текста недоступна. Проверьте текущий статус публикации."
        if not telegrams:
            return "Прежний канал Telegram недоступен в настройках. Верните его или закройте публикацию."
    expected = EXPECTED_CHANNELS.get()
    if expected is not None and channels != expected:
        return "Каналы публикации изменились. Откройте новое подтверждение."
    if not text_only and saved and channels != saved:
        return ("⛔ Каналы публикации изменились после подтверждения или начала отправки. "
                "Верните прежние настройки каналов и проверьте результат в них. "
                "Автоматическая отправка в новые каналы заблокирована.")
    if not text_only and set(_remaining_channels(saved or channels, marks)) - channels.keys():
        return "Прежний канал недоступен в настройках. Верните его или закройте публикацию."
    for key, stages in progress.items():
        if _platform(key) != "tg" or not stages.get("media") or marks.get(key) == "done":
            continue
        if text_only and not text_pending(marks.get(key), stages):
            continue
        if media_chat_id(saved.get(key, ""), stages) is None:
            return ("Числовой ID прежнего канала Telegram не сохранился. "
                    "Проверьте результат вручную или закройте публикацию.")
        if key not in telegrams or saved.get(key) != channels.get(key):
            return "Досылка текста в прежний канал Telegram недоступна."
    return None


def _prepare_posts(d, targets, marks, progress):
    did = d["id"]
    footer = json.loads(d["footer"]) if d.get("footer") is not None else post_footer.config()
    post = d["post"]
    if not marks and not progress:
        post = comparison.strip_review_labels(post, d)
        if post != d["post"]:
            if not post.strip():
                return None
            # Persist the text before the first send so both channels and retries use the same content.
            core._set(did, post=post)
    posts = {t.name: post_footer.render(post, _platform(t.name), footer) for t in targets}
    if d.get("footer") is None:
        core._set(did, footer=json.dumps(footer, ensure_ascii=False))
    return posts


def _pending_targets(targets, marks, progress):
    """Не повторяем успех. Дослать заведомо неотправленный текст можно без подтверждения дубля."""
    todo, risky = [], []
    for target in targets:
        mark = marks.get(target.name)
        if mark == "done":
            continue
        todo.append(target)
        if mark != "unknown":
            continue
        if (_platform(target.name) == "tg" and getattr(target, "supports_publish_resume", False)
                and text_pending(mark, progress.get(target.name) or {})):
            continue
        risky.append(target.name)
    return todo, risky


async def _confirm_retry(adapter, user_id, did, attempt, risky):
    core._set(did, status="pending")  # черновик снова рабочий: кнопки ниже
    d = core.get(did)
    summary, rows = core.publication_view(d, adapter)
    token = CONFIRM_SNAPSHOT.set(publication_snapshot(d))
    try:
        await adapter.send_menu(
            str(user_id),
            summary + f"\n\n⚠️ Прошлая публикация в {', '.join(map(_label, risky))} оборвалась: пост мог выйти.\n"
            "Проверьте канал. Если пост или недостающий текст уже там — подтвердите это кнопкой. "
            "Если его нет — разрешите повторную отправку.",
            [[("✅ Опубликовать ещё раз", f"d:okforce:{did}:{attempt}")],
             *(row for row in rows if row[0][1] != f"d:ok:{did}:{attempt}"),
             [("↩️ Не публиковать (пост остаётся на согласовании)", f"d:delno:{did}:{attempt}")]])
    finally:
        CONFIRM_SNAPSHOT.reset(token)
    return False, ""


def _record_progress(did, name, stage, value=True):
    current = json.loads(core.get(did).get("publish_progress") or "{}")
    channel = dict(current.get(name) or {})
    if stage == "media_chat_id":
        channel["media"] = True
    if value:
        channel[stage] = value
    else:
        channel.pop(stage, None)
    current[name] = channel
    core._set(did, publish_progress=json.dumps(current, ensure_ascii=False))


def _publication_error(did, target, marks, previous, exc):
    core.log.exception("publish failed")
    name = target.name
    errors = json.loads(core.get(did).get("publish_errors") or "{}")
    errors[name] = core.err(exc)[:180]
    core._set(did, publish_errors=json.dumps(errors, ensure_ascii=False))
    try:
        sure = target.not_sent(exc)
    except Exception:
        core.log.exception("Не удалось определить результат отправки в %s", name)
        sure = False
    if sure:  # Явный отказ текущей попытки не отменяет неопределённый результат предыдущей.
        if previous is None:
            marks.pop(name, None)
        else:
            marks[name] = previous
        core._set(did, published_to=core._dump_marks(marks))
    core._set(did, status="pending")
    done = [_label(k) for k, v in marks.items() if v == "done"]
    part = f"\nУже опубликовано: {', '.join(done)}." if done else ""
    tg_progress = json.loads(core.get(did).get("publish_progress") or "{}").get(name) or {}
    if _platform(name) == "tg" and text_pending(marks.get(name), tg_progress):
        tail = "Медиа опубликовано. После устранения ошибки нажмите «Дослать текст»."
    elif _platform(name) == "tg" and tg_progress.get("media"):
        tail = "Медиа опубликовано. Проверьте, появился ли текст, прежде чем подтверждать повтор."
    elif sure and previous != "unknown":
        tail = "Пост не вышел: исправьте причину и нажмите ✅ ещё раз."
    else:
        tail = "Пост мог всё же выйти — проверьте канал, прежде чем нажимать ✅ снова."
    return f"⚠️ Не удалось опубликовать в {_label(name)}: {core.err(exc)}{part}\n{tail}"


async def _send_channel(d, target, post, marks):
    did, name = d["id"], target.name
    previous = marks.get(name)
    marks[name] = "unknown"  # До обращения к каналу фиксируем возможность потери ответа.
    core._set(did, published_to=core._dump_marks(marks))
    started = time.monotonic()
    try:
        publish_kw = core.media_kw(d)
        if getattr(target, "supports_publish_resume", False):
            progress = json.loads(core.get(did).get("publish_progress") or "{}")
            resume = dict(progress.get(name) or {})
            publish_kw.update(resume=resume, progress=partial(_record_progress, did, name))
        await target.publish(d["photo"], post, **publish_kw)
    except Exception as exc:
        return _publication_error(did, target, marks, previous, exc)
    finally:
        core.log.info("timing stage=publish channel=%s seconds=%.3f", name, time.monotonic() - started)
    marks[name] = "done"
    errors = json.loads(core.get(did).get("publish_errors") or "{}")
    errors.pop(name, None)
    core._set(did, published_to=core._dump_marks(marks), publish_errors=json.dumps(errors, ensure_ascii=False))
    return None


async def _publish_inner(adapter: core.Adapter, user_id, did: int, attempt: int, force: bool = False,
                         *, text_only: bool = False) -> tuple[bool, str]:
    """Публикация с защитой от дублей: перед отправкой в канал ставим пометку «могло уйти»,
    после успеха — «опубликовано». Если ответ потерялся, повтор спросит подтверждение."""
    if not core.can_manage_draft(adapter, user_id, core.get(did)):
        return False, "⛔ У вас нет прав на этот пост."
    if not core._claim(did, "pending", "publishing"):
        return False, core.BUSY
    d = core.get(did)
    if not d:
        return True, "Черновик не найден."
    if d["attempts"] != attempt:
        core._set(did, status="pending")
        return False, core.STALE_DRAFT_NOTICE
    if force and CONFIRM_SNAPSHOT.get() is not None and CONFIRM_SNAPSHOT.get() != publication_snapshot(d):
        core._set(did, status="pending")
        return False, "Результат изменился или подтверждение устарело. Откройте статус публикации заново."

    targets = core.publication_targets(d, adapter)
    channels = core.publication_channels(targets)
    saved = _saved_channels(d)
    marks = core._parse_marks(d.get("published_to"))
    progress = json.loads(d.get("publish_progress") or "{}")
    if _recover_telegram_mark(marks, progress):
        core._set(did, published_to=core._dump_marks(marks))
    if not text_only and publication_complete(d, adapter, marks):
        await core.finish_publication(d, adapter, user_id)
        return True, "✅ Опубликовано."
    telegrams = {t.name: t for t in targets if _platform(t.name) == "tg" and getattr(t, "supports_publish_resume", False)}
    problem = _channel_problem(channels, saved, marks, progress, telegrams, text_only=text_only)
    if problem:
        core._set(did, status="pending")
        return False, problem
    if text_only:
        targets = [t for k, t in telegrams.items() if text_pending(marks.get(k), progress.get(k) or {})]
    if not saved:
        core._set(did, publication_channels=json.dumps(channels, ensure_ascii=False))
    posts = _prepare_posts(d, targets, marks, progress)
    if posts is None:
        core._set(did, status="pending")
        return False, "В черновике остались только служебные подписи. Добавьте текст поста и подтвердите публикацию."

    todo, risky = _pending_targets(targets, marks, progress)
    if risky and not force:
        return await _confirm_retry(adapter, user_id, did, attempt, risky)

    if todo:
        core._set(did, publish_seq=d["publish_seq"] + 1)
    for target in todo:
        error = await _send_channel(d, target, posts[target.name], marks)
        if error:
            return False, error

    if publication_complete(core.get(did), adapter, marks):
        await core.finish_publication(d, adapter, user_id)
        return True, "✅ Опубликовано."
    core._set(did, status="pending")
    return True, "✅ Текст отправлен в Telegram."
