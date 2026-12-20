"""Прямые запросы к OpenAI Responses API. Адрес и ключ отделены от LLM_BASE_URL."""
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

import core

BASE_URL = "https://api.openai.com/v1/"
ASTRA = "gpt-6.3-astra"
LUNA = "gpt-6-luna"
MODELS = {LUNA: "GPT-6 Luna", "gpt-6.2-sol": "GPT-6.2 Sol", ASTRA: "GPT-6.3 Astra"}
EFFORTS = {"none": "Без мышления", "low": "Низкий", "medium": "Средний", "high": "Высокий",
           "xhigh": "Очень высокий", "max": "Максимальный"}
# В общий лимит входят и скрытые токены рассуждения, и текст ответа.
LIMITS = {"none": 1500, "low": 3000, "medium": 5000, "high": 8000, "xhigh": 12000, "max": 16000}
# Отличаем прямую Luna от одноимённой модели AITunnel, в том числе в старых черновиках.
PROFILES = {f"openai/{model}:{effort}": (model, effort) for model in MODELS for effort in EFFORTS
            if model == LUNA or effort != "none"}


def configured() -> bool:
    return core.PROVIDER == "openai" and bool(core.env("OPENAI_API_KEY"))


def config_problem() -> str | None:
    key = core.env("OPENAI_API_KEY")
    if not key:
        return None
    if (key == core.env("LLM_API_KEY") or "aitunnel" in key.lower() or not key.isascii()
            or not key.isprintable() or " " in key):
        return "Для OPENAI_API_KEY нужен отдельный ключ OpenAI. Проверьте настройки ключей в .env."
    return None


def _client() -> httpx.AsyncClient:
    if not configured() or config_problem():
        raise core.PermanentGeneration("Проверьте OPENAI_API_KEY в настройках бота.")
    return httpx.AsyncClient(base_url=BASE_URL, follow_redirects=False, timeout=httpx.Timeout(240, connect=15),
                             headers={"Authorization": f"Bearer {core.env('OPENAI_API_KEY')}"})


class _UploadRejected(core.PermanentGeneration):
    """Files API однозначно отказал в загрузке до вызова модели."""


async def _request(client: httpx.AsyncClient, endpoint: str, **kwargs) -> dict:
    # Не передаём текст HTTP-ошибки в чат. В нём могут быть части ключа и материала.
    try:
        response = await client.post(endpoint, **kwargs)
    except httpx.RequestError as exc:
        if endpoint == "files":
            raise RuntimeError("Не удалось загрузить видео в OpenAI.") from exc
        raise core.AmbiguousGeneration("Связь с OpenAI прервалась. Проверьте расходы перед повтором.") from exc
    code = response.status_code
    if endpoint == "files" and code in (413, 415):
        raise _UploadRejected("OpenAI не принял размер или формат видео.")
    if code == 429:
        raise RuntimeError("OpenAI ограничил запросы (429). Проверьте лимиты и баланс.")
    if 400 <= code < 500 and code != 408:
        raise core.PermanentGeneration(f"OpenAI отклонил запрос ({code}). Проверьте ключ и доступ к модели и файлам.")
    if response.is_success:
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
    if endpoint == "files":
        raise RuntimeError("OpenAI не подтвердил загрузку видео.")
    raise core.AmbiguousGeneration(f"Результат запроса OpenAI неизвестен (HTTP {code}). Проверьте расходы перед повтором.")


def _answer(data: dict, *, video: bool) -> str:
    if data.get("status") == "incomplete":
        raise core.IncompleteGeneration("OpenAI не закончил ответ. Уменьшите уровень мышления или сократите материал.")
    items = data.get("output")
    if data.get("status") != "completed" or not isinstance(items, list):
        raise core.AmbiguousGeneration("Нет подтверждённого ответа OpenAI. Проверьте расходы перед повтором.")
    items = [item for item in items if isinstance(item, dict)]
    if video:
        reads = {item["call_id"] for item in items if item.get("type") == "video_read_call"
                 and item.get("status") == "completed" and item.get("call_id")}
        if not any(item.get("type") == "video_read_call_output" and item.get("call_id") in reads
                   and item.get("execution") == "server" and item.get("status") == "completed"
                   and isinstance(result := item.get("output"), dict) and (result.get("frames") or result.get("audio"))
                   for item in items):
            raise core.IncompleteGeneration("OpenAI не подтвердил чтение ролика. Сводка не сохранена.")
    text = []
    for item in items:
        if (item.get("type") != "message" or item.get("role") != "assistant" or item.get("phase") == "commentary"
                or item.get("status", "completed") != "completed"):
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                text.append(part["text"])
    answer = "\n".join(text).strip()
    if not answer:
        raise core.IncompleteGeneration("OpenAI не вернул готовый текст.")
    return answer


def _payload(model: str, effort: str, content: list[dict]) -> dict[str, Any]:
    return {"model": model, "reasoning": {"effort": effort}, "max_output_tokens": LIMITS[effort], "store": False,
            "input": [{"role": "user", "content": content}]}


async def post(profile: str, system: str, text: str, b64: str | None) -> str:
    model, effort = PROFILES[profile]
    content = [{"type": "input_text", "text": text}]
    if b64:
        content.insert(0, {"type": "input_image", "detail": "auto", "image_url": f"data:image/jpeg;base64,{b64}"})
    payload = _payload(model, effort, content)
    payload["instructions"] = system
    async with _client() as client:
        return _answer(await _request(client, "responses", json=payload), video=False)


async def _upload_video(client: httpx.AsyncClient, path: Path, original: Path | None,
                        preflight: Callable[[], None] | None) -> dict:
    # Запасной файл допустим только до платного запроса. Не повторяем ошибки сети.
    fields = {"purpose": "user_data", "expires_after[anchor]": "created_at", "expires_after[seconds]": "3600"}
    async def upload(video: Path) -> dict:
        with video.open("rb") as stream:
            return await _request(client, "files", data=fields, files={"file": ("video.mp4", stream, "video/mp4")})

    if original is not None and original.is_file() and 0 < original.stat().st_size <= core.MAX_VIDEO_INPUT_BYTES:
        try:
            return await upload(original)
        except _UploadRejected:
            if preflight is not None:
                preflight()
    if not 0 < path.stat().st_size <= core.MAX_VIDEO_BYTES:
        raise core.BadImage("Проверьте размер ролика перед разбором.")
    return await upload(path)


async def summarize_video(path: Path, prompt: str, *, original: Path | None = None, preflight: Callable[[], None] | None = None) -> str:
    """Для Astra предпочитаем совместимый исходник. Публикация всегда использует path."""
    async with _client() as client:
        upload = await _upload_video(client, path, original, preflight)
        file_id = upload.get("id")
        # ResponseHostedVideoReference допускает до 64 байт, дефис после file необязателен.
        if not isinstance(file_id, str) or not re.fullmatch(r"file[A-Za-z0-9_-]{0,60}", file_id):
            raise RuntimeError("OpenAI не вернул корректный идентификатор видео.")
        try:
            payload = _payload(ASTRA, "medium", [
                {"type": "input_video_reference", "execution": "server", "file_id": file_id},
                {"type": "input_text", "text": "Изучи кадры и послушай звук с помощью video_read. " + prompt},
            ])
            payload["tools"] = [{"type": "video_read", "execution": "server"}]
            if preflight is not None:
                preflight()
            return _answer(await _request(client, "responses", json=payload), video=True)
        finally:
            try:
                deleted = await client.delete(f"files/{file_id}", timeout=10)
                if deleted.status_code != 404:
                    deleted.raise_for_status()
            except httpx.HTTPError:
                core.log.warning("OpenAI не подтвердил удаление копии ролика. Для неё задан срок хранения один час.")
