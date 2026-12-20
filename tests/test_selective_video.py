"""Реальный FFmpeg, тестовые базы и HTTP-транспорт без сети."""
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import run
from test_openai_direct import dual as dual
from test_video_analysis import run_button
from test_video_and_modes import mp4 as mp4
from test_video_modes import pick

import configuration
import core
from services import media, openai_direct, review_media


def padded(mp4):
    n = 128 * 1024
    return mp4 + (n + 8).to_bytes(4, "big") + b"free" + bytes(n)


def ffmpeg(*args):
    return subprocess.run([core._ffmpeg(), "-nostdin", "-v", "error", *map(str, args)],
                          check=True, timeout=30, capture_output=True).stdout


def test_compatible_tracks_copied_without_tags_or_reencoding(mp4, tmp_path, monkeypatch, dual):
    source, clip = tmp_path / "source.mp4", tmp_path / "with-audio.mp4"
    source.write_bytes(mp4)
    ffmpeg("-i", source, "-f", "lavfi", "-i", "sine=frequency=440", "-shortest",
           "-c:v", "copy", "-c:a", "aac", "-metadata", "title=private-tag", clip)
    monkeypatch.setattr(media, "_transcode", lambda *a: pytest.fail("unnecessary transcode"))
    video, preview = core.save_video(clip.read_bytes())
    try:
        assert media.original_path(Path(video)).read_bytes() == clip.read_bytes()
        assert b"private-tag" not in Path(video).read_bytes()
        for stream in ("v:0", "a:0"):
            def packets(path):
                return ffmpeg("-i", path, "-map", "0:" + stream, "-c", "copy", "-f", "data", "-")
            assert packets(clip) == packets(video) != b""
    finally:
        media.discard_media((video, preview))
    assert not media.original_path(Path(video)).exists()


@pytest.mark.parametrize("unsupported", [True, False])
def test_incompatible_codec_or_failed_remux_still_publishes(mp4, tmp_path, monkeypatch, dual, unsupported):
    source, clip = tmp_path / "source.mp4", tmp_path / "clip.mp4"
    source.write_bytes(mp4)
    if unsupported:
        ffmpeg("-i", source, "-c:v", "mpeg4", clip)
        monkeypatch.setattr(media, "_copy_streams", lambda *a: pytest.fail("unsupported codec"))
    else:
        clip = source
        monkeypatch.setattr(media, "_copy_streams", lambda *a: False)
    result = core.save_video(clip.read_bytes())
    try:
        video = Path(result[0])
        assert media._compatible(media._inspect(video)[1])
        assert media.original_path(video).exists() == (not unsupported)
        if unsupported:
            run(openai_direct.summarize_video(video, "Тест", original=media.original_path(video)))
            assert video.read_bytes() in dual[0].content and clip.read_bytes() not in dual[0].content
    finally:
        media.discard_media(result)


def test_over_publication_limit_auto_uploads_original_and_cleans_after_publish(mx, mp4, llm, dual, monkeypatch):
    monkeypatch.setattr(core, "MAX_VIDEO_BYTES", 64 * 1024)
    original = padded(mp4)
    pick(mx, "auto")
    did = run(core.submit(mx, "9", "Мастер", "", original, kind="video", source_key="large"))
    draft = core.get(did)
    public = Path(draft["video"])
    raw = media.original_path(public)
    assert public.stat().st_size <= core.MAX_VIDEO_BYTES < raw.stat().st_size
    assert raw.read_bytes() == original and original in dual[0].content
    assert str(raw) in core.draft_files(draft)
    assert mx.sent("approval_video")[-1][-1] == str(public)
    assert run(core.on_action(mx, "5", "okyes", did, 1))[0]
    assert mx.sent("publish_video")[-1][-1] == str(public)
    assert not public.exists() and not raw.exists()


def test_manual_album_original_survives_cleanup_but_not_rotation(mx, mp4, png, llm, dual):
    original = padded(mp4)
    items = [{"type": "image", "data": png}, {"type": "video", "data": original}]
    did = run(core.submit_album(mx, "9", "Мастер", "Работа", items))
    video = Path(core.draft_media(core.get(did))[1]["path"])
    raw = media.original_path(video)
    os.utime(raw, (time.time() - 7200,) * 2)
    core.housekeeping()
    assert raw.is_file()
    assert run(core.on_action(mx, "5", run_button(mx, did, 1, 2), did, 1))[0]
    assert original in dual[0].content
    assert run(core.on_action(mx, "5", "media_right_2", did, 2))[0]
    turned = Path(core.draft_media(core.get(did))[1]["path"])
    assert not raw.exists() and not media.original_path(turned).exists()
    dual.clear()
    assert run(core.on_action(mx, "5", run_button(mx, did, 3, 2), did, 3))[0]
    assert turned.read_bytes() in dual[0].content and original not in dual[0].content


def test_single_replacement_uses_input_limit_and_forgets_original(mx, mp4, llm, dual, monkeypatch):
    did = run(core.submit(mx, "9", "Мастер", "Тест", mp4, kind="video"))
    old = media.original_path(Path(core.get(did)["video"]))
    assert old.is_file()
    run(core.on_action(mx, "5", "media_replace_1", did, 1))
    waiting = core.WAITING_MEDIA[("max", "5")]
    monkeypatch.setattr(core, "MAX_ALBUM_BYTES", len(mp4))
    download = AsyncMock(return_value=padded(mp4))
    monkeypatch.setattr(mx, "_download", download, raising=False)
    run(review_media.receive(mx, "5", waiting, [{"type": "video"}], None))
    assert download.await_args.args[1] == core.MAX_VIDEO_INPUT_BYTES
    new = media.original_path(Path(core.get(did)["video"]))
    assert not old.exists() and new.read_bytes() == padded(mp4)
    run(core.on_action(mx, "5", "del", did, 2))
    run(core.on_action(mx, "5", "delyes", did, 2))
    assert not new.exists()


@pytest.mark.parametrize("album", [False, True])
def test_failed_submit_does_not_leave_original(mx, mp4, png, llm, dual, album):
    before = set(core.VIDEOS.iterdir())
    llm.reply = RuntimeError("Тестовый сбой")
    with pytest.raises(RuntimeError, match="Тестовый сбой"):
        if album:
            run(core.submit_album(mx, "9", "Мастер", "Работа", [{"type": "video", "data": mp4}, {"type": "image", "data": png}]))
        else:
            run(core.submit(mx, "9", "Мастер", "Работа", mp4, kind="video"))
    assert set(core.VIDEOS.iterdir()) == before


@pytest.mark.parametrize("status", [413, 415, 429, 500])
def test_fallback_only_for_rejected_upload(tmp_path, mp4, dual, monkeypatch, status):
    public, original = tmp_path / "clip.mp4", tmp_path / "source.mp4"
    public.write_bytes(mp4)
    original.write_bytes(padded(mp4))
    client = openai_direct._client()
    send = client.post
    attempts = []

    async def intercept(endpoint, **kwargs):
        if endpoint == "files":
            attempts.append(kwargs["files"]["file"][1].name)
            if len(attempts) == 1:
                return httpx.Response(status)
        return await send(endpoint, **kwargs)

    monkeypatch.setattr(client, "post", intercept)
    monkeypatch.setattr(openai_direct, "_client", lambda: client)
    request = openai_direct.summarize_video(public, "Тест", original=original)
    if status in (413, 415):
        run(request)
        assert attempts == [str(original), str(public)]
        assert [r.url.path for r in dual] == ["/v1/files", "/v1/responses", "/v1/files/file-test"]
    else:
        with pytest.raises(RuntimeError):
            run(request)
        assert attempts == [str(original)] and not dual


def test_configurable_input_limit(monkeypatch):
    monkeypatch.setenv("MAX_VIDEO_INPUT_MB", "200")
    assert configuration.validate() is None
    monkeypatch.setenv("MAX_VIDEO_INPUT_MB", "201")
    assert "MAX_VIDEO_INPUT_MB" in configuration.validate()
