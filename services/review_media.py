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
from services import video_analysis
from services.media import discard_media, draft_attachments, prepare_attachment, rotate_attachment

PROMPT = "Пришлите фото или видео одним сообщением."
MISSING_ATTACHMENT = "Вложение не найдено. Откройте актуальный список."
PANEL_ACTION = re.compile(r"media_(open|back)(?:_([0-9]{1,2}))?(?:_turn_([0-9]{1,2}))?")
TURN_DIRECTIONS = {"left": "↶ Влево", "right": "↷ Вправо", "half": "↻ На 180°"}


async def on_action(adapter, uid, action, draft):
    if adapter.name != "max":
        return False, "Вложения редактируются в MAX."
    if core._parse_marks(draft.get("published_to")) or draft.get("publish_progress") not in (None, "", "{}"):
        return False, "Публикация уже началась. Вложения менять нельзя."
    if panel := PANEL_ACTION.fullmatch(action):
        return await _show_panel(adapter, uid, draft, panel)

    items = draft_attachments(draft)
    if action == "media_add":
        if len(items) >= core.MAX_ALBUM_ITEMS:
            return False, f"В посте уже {core.MAX_ALBUM_ITEMS} вложений. Сначала удалите одно из них."
        return _request_upload(adapter, uid, draft, None)

    verb, _, suffix = action.rpartition("_")
    direction = verb.removeprefix("media_")
    if not re.fullmatch(r"[0-9]{1,2}", suffix) or not 1 <= int(suffix) <= len(items):
        return False, MISSING_ATTACHMENT
    index = int(suffix) - 1
    if direction == "replace":
        return _request_upload(adapter, uid, draft, index)
    if direction == "remove":
        del items[index]
        return await core._guard(_save(adapter, uid, draft, items, set()))
    if direction in TURN_DIRECTIONS:
        return await core._guard(_turn(adapter, uid, draft, items, index, direction))
    return False, MISSING_ATTACHMENT


def _request_upload(adapter, uid, draft, index: int | None):
    from services.menus import clear_input

    did, attempt = draft["id"], draft["attempts"]
    clear_input(adapter, uid)
    spaces.clear_root_workspace_input(uid)
    spaces.select_for_draft_input(uid)
    key = (adapter.name, str(uid))
    core.WAITING_MEDIA[key] = {"did": did, "attempt": attempt, "index": index, "token": secrets.token_urlsafe(8)}
    return False, (f"Пришлите одно фото или видео вместо вложения №{index + 1}." if index is not None else PROMPT)


async def _show_panel(adapter, uid, draft, panel):
    did, attempt = draft["id"], draft["attempts"]
    mode, slot, turn = panel.groups()
    options = json.loads(draft.get("candidates") or "[]")
    if slot is not None and (int(slot) >= len(options) or not options[int(slot)].get("post")):
        return False, "Этот вариант недоступен."
    if mode == "back":
        if slot is None:
            return False, "Откройте актуальную карточку поста."
        rows = comparison.approval_rows(did, attempt, int(slot)) + video_analysis.card_rows(draft)
        await adapter.send_menu(str(uid), options[int(slot)]["post"], rows)
        return False, ""

    items = draft_attachments(draft)
    open_action = f"media_open_{slot}" if slot is not None else "media_open"
    if turn is not None:
        number = int(turn)
        if not 1 <= number <= len(items):
            return False, MISSING_ATTACHMENT
        rows = [[(label, f"d:media_{direction}_{number}:{did}:{attempt}") for direction, label in TURN_DIRECTIONS.items()],
                [("← К вложениям", f"d:{open_action}:{did}:{attempt}")]]
        await adapter.send_menu(str(uid), f"Повернуть вложение №{number}", rows)
    else:
        back = f"media_back_{slot}" if slot is not None else ("show" if options else "back")
        text, rows = _attachment_list(items, did, attempt, open_action, back)
        await adapter.send_menu(str(uid), text, rows)
    return False, ""


def _attachment_list(items, did, attempt, open_action, back):
    lines = [f"Вложения поста №{did} · {len(items)} из {core.MAX_ALBUM_ITEMS}"]
    rows = []
    for number, item in enumerate(items, 1):
        lines.append(f"№{number} · {'Видео' if item['type'] == 'video' else 'Фото'}")
        rows.append([(f"↻ Повернуть №{number}", f"d:{open_action}_turn_{number}:{did}:{attempt}"),
                     (f"Заменить №{number}", f"d:media_replace_{number}:{did}:{attempt}"),
                     (f"Удалить №{number}", f"d:media_remove_{number}:{did}:{attempt}")])
    if len(items) < core.MAX_ALBUM_ITEMS:
        rows.append([("➕ Добавить", f"d:media_add:{did}:{attempt}")])
    rows.append([("← К посту", f"d:{back}:{did}:{attempt}")])
    return "\n".join(lines), rows


async def _turn(adapter, uid, draft, items, index, direction):
    item = items[index]
    path, preview = await resources.media(rotate_attachment, item["type"], item["path"], direction, discard=discard_media)
    items[index] = {**item, "path": path, "preview": preview}
    return await _save(adapter, uid, draft, items, {path, preview})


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
            if len(attachments) > 1:
                limit = min(limit, core.MAX_ALBUM_BYTES - total)
            data = await max_queue.download(adapter, att, limit, kind, source_key, slot)
            total += len(data)
            item = await prepare_attachment({"type": kind, "data": data})
            del data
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
                      revision_seq=revision, video_analysis=video_analysis.retained(current, items), commit=False)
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
