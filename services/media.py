"""Фото, видео и альбомы."""
import io
import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

import core
import resources
from services import openai_direct


def caption_ok(text: str | None) -> bool:
    """Без описания нейросеть выдаёт «воду», поэтому такое фото не принимаем (REQUIRE_CAPTION=0 — отключить)."""
    if core.env("REQUIRE_CAPTION", "1") == "0":
        return True
    return len((text or "").strip()) >= int(core.env("MIN_CAPTION_CHARS", "8"))


def _ffmpeg() -> str:
    try:
        import imageio_ffmpeg  # ffmpeg в виде Python-пакета: в образе Docker ничего ставить не нужно
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def _inspect(path: Path) -> tuple[float | None, list[str]]:
    """В образе есть FFmpeg, но нет ffprobe. Не принимаем текст из тегов за дорожки."""
    try:
        p = subprocess.run([core._ffmpeg(), "-nostdin", "-hide_banner", "-protocol_whitelist", "file", "-i", str(path)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return None, []
    m = re.search(r"^  Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr, re.MULTILINE)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    streams = re.findall(r"^  Stream #0:\d+(?:\[.*?\])?(?:\([^)]*\))?: (.+)$", p.stderr, re.MULTILINE)
    return dur, streams


def _probe(path: Path) -> tuple[float | None, bool]:
    dur, streams = _inspect(path)
    return dur, any(s.startswith("Video:") for s in streams)


def _compatible(streams: list[str]) -> bool:
    video = [s for s in streams if s.startswith("Video:")]
    audio = [s for s in streams if s.startswith("Audio:")]
    return (len(video) == 1 and video[0].startswith("Video: h264 ") and "attached pic" not in video[0]
            and re.search(r", yuv420p\b", video[0]) is not None
            and len(audio) <= 1 and all(s.startswith("Audio: aac ") for s in audio))


def _original_mp4(path: Path, streams: list[str]) -> bool:
    # MAX даёт имя video.mp4 независимо от содержимого. Не передаём лишние дорожки.
    if not all(s.startswith(("Video:", "Audio:")) for s in streams):
        return False
    with path.open("rb") as f:
        header = f.read(12)
    return header[4:8] == b"ftyp" and header[8:12] in {
        b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ",
    }


def original_path(video: Path) -> Path:
    """Путь привязан к уникальной версии видео, в том же рабочем пространстве."""
    return video.with_suffix(".source.mp4")


def _contact_sheet(video: Path, times: list[float]) -> str:
    """Склеиваем кадры слева направо в одну картинку: нейросеть получает один JPEG, как и с обычным фото."""
    frames = []
    for t in times:
        tmp = core.PHOTOS / f"frame_{uuid.uuid4().hex}.jpg"
        try:
            subprocess.run([core._ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
                            "-ss", f"{t:.2f}", "-threads", "2", "-i", str(video), "-frames:v", "1",
                            "-vf", "scale=640:-2", "-y", str(tmp)],
                           capture_output=True, timeout=60)
            if tmp.exists() and tmp.stat().st_size:
                with Image.open(tmp) as im:
                    frames.append(im.convert("RGB"))
        except (subprocess.TimeoutExpired, OSError, UnidentifiedImageError):
            pass
        finally:
            tmp.unlink(missing_ok=True)
    if not frames:
        raise core.BadImage("Не получилось прочитать кадры из видео")
    sheet = Image.new("RGB", (sum(f.width for f in frames), max(f.height for f in frames)))
    x = 0
    for f in frames:
        sheet.paste(f, (x, 0))
        x += f.width
    if sheet.width > 1600:
        sheet = sheet.resize((1600, max(1, sheet.height * 1600 // sheet.width)))
    path = core.PHOTOS / f"{uuid.uuid4().hex}.jpg"
    try:
        sheet.save(path, "JPEG", quality=85)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return str(path)


def save_video(data: bytes, filename: str = "") -> tuple[str, str]:
    """Сохраняет видео и склейку из трёх кадров (начало, середина, конец) для нейросети и превью.
    Возвращает (путь к видео, путь к картинке). Бросает BadImage, если это не видео или оно слишком большое/длинное."""
    if len(data) > core.MAX_VIDEO_INPUT_BYTES:
        raise core.BadImage(f"Видео больше {core.MAX_VIDEO_INPUT_BYTES // 1024 // 1024} МиБ")
    ext = Path(filename).suffix.lower()
    path = core.VIDEOS / f"{uuid.uuid4().hex}{ext if ext in core._VIDEO_EXT else '.mp4'}"
    try:
        path.write_bytes(data)
        return _encode_video(path)
    finally:
        path.unlink(missing_ok=True)


def _copy_streams(path: Path, output: Path) -> bool:
    """Перепаковываем в MP4 без потерь. Не публикуем исходные теги и главы."""
    try:
        result = subprocess.run([
            core._ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
            "-protocol_whitelist", "file", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
            "-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy", "-movflags", "+faststart", "-y", str(output),
        ], capture_output=True, timeout=60)
        return result.returncode == 0 and 0 < output.stat().st_size <= core.MAX_VIDEO_BYTES
    except (subprocess.TimeoutExpired, OSError):
        return False


def _encode_video(path: Path, rotation: str = "") -> tuple[str, str]:
    dur, streams = _inspect(path)
    if not dur or not any(s.startswith("Video:") and "attached pic" not in s for s in streams):
        raise core.BadImage("Не получилось открыть файл — это не видео")
    if dur > core.MAX_VIDEO_SEC:
        raise core.BadImage(f"Видео длиннее {core.MAX_VIDEO_SEC} с")
    output = core.VIDEOS / f"{uuid.uuid4().hex}.mp4"
    compatible = not rotation and _compatible(streams)
    try:
        if not (compatible and path.stat().st_size <= core.MAX_VIDEO_BYTES and _copy_streams(path, output)):
            _transcode(path, output, dur, rotation)
        if (compatible and openai_direct.configured() and core.env("LLM_VISION", "1") != "0"
                and _original_mp4(path, streams)):
            path.replace(original_path(output))
        times = [dur * 0.15, dur * 0.5, dur * 0.85] if dur > 2 else [0.0]
        return str(output), core._contact_sheet(output, times)
    except BaseException:
        discard_media(str(output))
        raise


def _transcode(path: Path, output: Path, dur: float, rotation: str) -> None:
    # Уже подготовленное видео поворачиваем в текущем разрешении.
    filters = rotation or "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    # Оставляем запас под аудио и контейнер в лимите готового файла.
    rate = max(32, int(core.MAX_VIDEO_BYTES * 8 * 0.9 / max(1, dur) / 1000) - 128)
    try:
        converted = subprocess.run([
            core._ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file", "-threads", "2", "-i", str(path),
            "-map", "0:V:0", "-map", "0:a:0?", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
            "-vf", filters,
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "23",
            "-maxrate", f"{rate}k", "-bufsize", f"{rate * 2}k",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", "-y", str(output),
        ], capture_output=True, timeout=300)
        size = output.stat().st_size
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise core.BadImage("Не получилось подготовить видео для публикации") from exc
    if converted.returncode or not size:
        raise core.BadImage("Не получилось подготовить видео для публикации")
    if size > core.MAX_VIDEO_BYTES:
        raise core.BadImage(f"После обработки видео больше {core.MAX_VIDEO_BYTES // 1024 // 1024} МБ")


def rotate_attachment(kind: str, source: str, direction: str) -> tuple[str, str]:
    if kind == "video":
        filters = {"right": "transpose=clock", "left": "transpose=cclock", "half": "hflip,vflip"}
        return _encode_video(Path(source), filters[direction])
    turns = {"right": Image.Transpose.ROTATE_270, "left": Image.Transpose.ROTATE_90, "half": Image.Transpose.ROTATE_180}
    output = core.PHOTOS / f"{uuid.uuid4().hex}.jpg"
    try:
        with Image.open(source) as original, ImageOps.exif_transpose(original) as oriented:
            with oriented.transpose(turns[direction]) as rotated:
                rotated.save(output, "JPEG", quality=88)
    except BaseException as exc:
        output.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise core.BadImage("Не получилось повернуть фото") from exc
        raise
    return str(output), str(output)


def draft_media(d: dict) -> list[dict]:
    return json.loads(d.get("media") or "[]")


def draft_attachments(d: dict) -> list[dict]:
    """Вернуть вложения и для альбомов, и для прежних черновиков с одним файлом."""
    if items := core.draft_media(d):
        return items
    if d.get("video"):
        return [{"type": "video", "path": d["video"], "preview": d["photo"]}]
    if d.get("photo"):
        return [{"type": "image", "path": d["photo"], "preview": d["photo"]}]
    return []


def _with_originals(paths) -> set[str]:
    files = {p for p in paths if p}
    for path in list(files):
        video = Path(path)
        if re.fullmatch(r"[0-9a-f]{32}\.mp4", video.name):
            source = original_path(video)
            if source.is_file():
                files.add(str(source))
    return files


def discard_media(result):
    for path in _with_originals(result if isinstance(result, tuple) else (result,)):
        core._unlink(path)


async def prepare_attachment(item):
    if item["type"] == "video":
        path, preview = await resources.media(core.save_video, item["data"], "video.mp4", discard=discard_media)
    elif item["type"] == "image":
        path = preview = await resources.media(core.save_photo, item["data"], discard=discard_media)
    else:
        raise core.BadImage("Пост может содержать только фото и видео")
    return {"type": item["type"], "path": path, "preview": preview}


def draft_files(d: dict) -> set[str]:
    paths = {d.get("photo"), d.get("video")}
    for item in core.draft_media(d):
        paths.update((item["path"], item["preview"]))
    return _with_originals(paths)


def media_kw(d: dict) -> dict:
    media = core.draft_media(d)
    if media:
        return {"media": media}
    return {"video": d["video"]} if d.get("video") else {}


def album_preview(media: list[dict]) -> str:
    """Все вложения в одном пронумерованном превью для LLM; исходники сохраняются отдельно."""
    sheet = Image.new("RGB", (1600, 450 * ((len(media) + 1) // 2)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, item in enumerate(media):
        with Image.open(item["preview"]) as im:
            tile = ImageOps.contain(im.convert("RGB"), (780, 410))
        x, y = (i % 2) * 800, (i // 2) * 450
        sheet.paste(tile, (x + 10, y + 30))
        draw.text((x + 10, y + 8), f"{i + 1}: {item['type']}", fill="black")
        tile.close()
    path = core.PHOTOS / f"{uuid.uuid4().hex}.jpg"
    try:
        sheet.save(path, "JPEG", quality=88)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    finally:
        sheet.close()
    return str(path)


def _pixel_limit(fmt: str | None) -> int:
    return {"JPEG": core.MAX_PIXELS_JPEG, "MPO": core.MAX_PIXELS_JPEG, "HEIF": core.MAX_PIXELS_HEIF}.get(fmt or "", core.MAX_PIXELS_OTHER)


def save_photo(data: bytes) -> str:
    """Приводим любое фото к JPEG до 1600px: так оно проходит лимиты и нейросети, и мессенджеров.
    Ошибки содержимого — ValueError: это ошибка пользователя, а не сбой бота."""
    if len(data) > core.MAX_PHOTO_BYTES:
        raise core.BadImage("Файл слишком большой (больше 25 МБ)")
    try:
        Image.init()
        formats = tuple(fmt for fmt in ("JPEG", "PNG", "WEBP", "HEIF", "AVIF", "GIF", "BMP", "TIFF") if fmt in Image.OPEN)
        with Image.open(io.BytesIO(data), formats=formats) as original:
            w, h = original.size
            if w * h > core._pixel_limit(original.format):
                raise core.BadImage(f"Слишком большое разрешение ({w}×{h}). Пришлите фото поменьше")
            if original.format in ("JPEG", "MPO"):
                original.draft("RGB", (1600, 1600))
            with ImageOps.exif_transpose(original) as rotated:
                img: Image.Image = rotated.convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise core.BadImage("Не получилось открыть файл — это не изображение") from e
    img.thumbnail((1600, 1600))
    # sendPhoto Telegram: отношение сторон не должно превышать 20.
    w, h = img.size
    if max(w, h) > 20 * min(w, h):
        padded = ImageOps.pad(img, (max(w, (h + 19) // 20), max(h, (w + 19) // 20)), color="white")
        img.close()
        img = padded
    core.PHOTOS.mkdir(parents=True, exist_ok=True)
    path = core.PHOTOS / f"{uuid.uuid4().hex}.jpg"  # уникальное имя: альбомы приходят одновременно
    try:
        img.save(path, "JPEG", quality=88)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    finally:
        img.close()
    return str(path)
