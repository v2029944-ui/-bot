"""Редактирование фото и видео в существующем черновике."""
import json
import re
import secrets
from pathlib import Path

import comparison
import core
import max_queue
import ops
import resources
import spaces
from services.media import discard_media, draft_attachments, prepare_attachment

PROMPT = "Пришлите фото или видео одним сообщением."
PANEL_ACTION = re.compile(r"media_(open|back)(?:_([0-9]{1,2}))?")


async def on_action(adapter, uid, action, draft):
    if adapter.name != "max":
        return False, "Вложения редактируются в MAX."
    if core._parse_marks(draft.get("published_to")) or draft.get("publish_progress") not in (None, "", "{}"):
        return False, "Публикация уже началась. Вложения менять нельзя."
    did, attempt = draft["id"], draft["attempts"]
    panel = PANEL_ACTION.fullmatch(action)
    if panel:
        mode, slot = panel.groups()
        options = json.loads(draft.get("candidates") or "[]")
        if slot is not None and (int(slot) >= len(options) or not options[int(slot)].get("post")):
            return False, "Этот вариант недоступен."
        if mode == "back":
            if slot is None:
                return False, "Откройте актуальную карточку поста."
            await adapter.send_menu(str(uid), options[int(slot)]["post"], comparison.approval_rows(did, attempt, int(slot)))
            return False, ""

        items = draft_attachments(draft)
        lines = [f"Вложения поста №{did} · {len(items)} из {core.MAX_ALBUM_ITEMS}"]
        rows = []
        for number, item in enumerate(items, 1):
            lines.append(f"№{number} · {'Видео' if item['type'] == 'video' else 'Фото'}")
            rows.append([(f"Заменить №{number}", f"d:media_replace_{number}:{did}:{attempt}"),
                         (f"Удалить №{number}", f"d:media_remove_{number}:{did}:{attempt}")])
        if len(items) < core.MAX_ALBUM_ITEMS:
            rows.append([("➕ Добавить", f"d:media_add:{did}:{attempt}")])
        back = f"media_back_{slot}" if slot is not None else ("show" if options else "back")
        rows.append([("← К посту", f"d:{back}:{did}:{attempt}")])
        await adapter.send_menu(str(uid), "\n".join(lines), rows)
        return False, ""

    items = draft_attachments(draft)
    index: int | None = None
    if action != "media_add":
        verb, _, suffix = action.rpartition("_")
        if (verb not in ("media_replace", "media_remove") or not suffix.isascii()
                or not suffix.isdecimal() or len(suffix) > 2 or not 1 <= int(suffix) <= len(items)):
            return False, "Вложение не найдено. Откройте актуальный список."
        index = int(suffix) - 1
        if verb == "media_remove":
            del items[index]
            return await core._guard(_save(adapter, uid, draft, items, set()))
    elif len(items) >= core.MAX_ALBUM_ITEMS:
        return False, f"В посте уже {core.MAX_ALBUM_ITEMS} вложений. Сначала удалите одно из них."

    from services.menus import clear_input

    clear_input(adapter, uid)
    spaces.clear_root_workspace_input(uid)
    spaces.select_for_draft_input(uid)
    key = (adapter.name, str(uid))
    core.WAITING_MEDIA[key] = {"did": did, "attempt": attempt, "index": index, "token": secrets.token_urlsafe(8)}
    return False, (f"Пришлите одно фото или видео вместо вложения №{index + 1}." if index is not None else PROMPT)


async def receive(adapter, uid, waiting, attachments, source_key):
    key = (adapter.name, str(uid))
    if core.WAITING_MEDIA.get(key) != waiting:
        await adapter.notify(uid, "Форма правки вложений уже закрыта. Откройте актуальную карточку поста.")
        return
    draft = core.get(waiting["did"])
    if not _editable(adapter, uid, draft, waiting["attempt"]):
        core.WAITING_MEDIA.pop(key, None)
        await adapter.notify(uid, "Вложения уже нельзя изменить. Откройте актуальную карточку поста.")
        return
    items = draft_attachments(draft)
    index = waiting["index"]
    if index is not None and len(attachments) != 1:
        await adapter.notify(uid, "Для замены пришлите одно фото или видео.")
        return
    if index is None and len(items) + len(attachments) > core.MAX_ALBUM_ITEMS:
        await adapter.notify(uid, f"В посте может быть до {core.MAX_ALBUM_ITEMS} вложений. Пришлите меньше файлов.")
        return
    new_files: set[str] = set()
    try:
        total = 0
        prepared = []
        for slot, att in enumerate(attachments):
            kind = att["type"]
            limit = core.MAX_VIDEO_INPUT_BYTES if kind == "video" else core.MAX_PHOTO_BYTES
            data = await max_queue.download(adapter, att, min(limit, core.MAX_ALBUM_BYTES - total), kind, source_key, slot)
            total += len(data)
            item = await prepare_attachment({"type": kind, "data": data})
            new_files.update((item["path"], item["preview"]))
            prepared.append(item)
        if index is None:
            items.extend(prepared)
        else:
            items[index] = prepared[0]
    except BaseException as exc:
        discard_media(tuple(new_files))
        if not isinstance(exc, core.BadImage):
            raise
        await adapter.notify(uid, core.err(exc))
        return
    saved, message = await _save(adapter, uid, draft, items, new_files, waiting)
    if not saved and core.WAITING_MEDIA.get(key) == waiting and not _editable(
            adapter, uid, core.get(draft["id"]), draft["attempts"]):
        core.WAITING_MEDIA.pop(key, None)
    if message:
        await adapter.notify(uid, message)


def _editable(adapter, uid, draft, attempt):
    return (draft and draft["status"] == "pending" and draft["attempts"] == attempt
            and not core._parse_marks(draft.get("published_to"))
            and draft.get("publish_progress") in (None, "", "{}")
            and core.can_manage_draft(adapter, uid, draft))


async def _save(adapter, uid, draft, items, new_files, waiting=None):
    from services.review import _next_revision

    did, attempt = draft["id"], draft["attempts"]
    committed = False
    try:
        photo, video, album = "", "", []
        if len(items) > 1:
            if sum(Path(i["path"]).stat().st_size for i in items) > core.MAX_ALBUM_BYTES:
                return False, "Общий размер готовых вложений больше 100 МиБ. Уменьшите вложения."
            photo = await resources.media(core.album_preview, items, discard=discard_media)
            new_files.add(photo)
            album = items
        elif items:
            photo = items[0]["preview"]
            if items[0]["type"] == "video":
                video = items[0]["path"]

        key = (adapter.name, str(uid))
        current = core.get(did)
        if not _editable(adapter, uid, current, attempt) or (waiting and core.WAITING_MEDIA.get(key) != waiting):
            return False, "Черновик или форма правки изменились. Откройте пост заново."
        revision = _next_revision(current)
        try:
            core._set(did, photo=photo, video=video, media=json.dumps(album), attempts=revision,
                      revision_seq=revision, commit=False)
            for recipient in core.draft_recipients(current, adapter):
                ops.enqueue(adapter, recipient, did, commit=False)
            core.db.commit()
        except BaseException:
            core.db.rollback()
            raise
        committed = True
        if waiting:
            core.WAITING_MEDIA.pop(key, None)
        obsolete = core.draft_files(current) - core.draft_files(core.get(did))
        if forget := getattr(adapter, "forget_uploads", None):
            forget(obsolete)
        discard_media(tuple(obsolete))
        delivered = await ops.flush_deferred(did=did)
        return True, "" if delivered else "Вложения сохранены. Откройте новый вариант через «На проверке»."
    finally:
        if not committed:
            discard_media(tuple(new_files))
