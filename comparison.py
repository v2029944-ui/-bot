"""Общий выбор моделей для постов. Настройки AITunnel и прямого OpenAI хранятся отдельно."""
import contextvars
import hashlib
import json
import math
import secrets

import httpx

import dialog_state
import resources
import spaces
from services import openai_direct

MODEL: contextvars.ContextVar[str | None] = contextvars.ContextVar("generation_model", default=None)
MAX_MODELS = 4
PAGE_SIZE = 8
POLICY_VERSION = 5
DEFAULT_MODEL = "gpt-6-luna"
PREVIOUS_DEFAULT_MODEL = "gpt-4.1-mini"
BUDGET_MODELS = frozenset({DEFAULT_MODEL, PREVIOUS_DEFAULT_MODEL, "gpt-4.1-nano", "gpt-4o-mini",
                           "gpt-5-mini", "gemini-2.5-flash-lite", "gemini-3.1-flash-lite",
                           "gemini-3.5-flash-lite", "claude-haiku-5.5"})


class Options(str):
    options: list[dict]
    def __new__(cls, options):
        obj = super().__new__(cls, next(o["post"] for o in options if o.get("post")))
        obj.options = options
        return obj


def approval_rows(did, attempt, index):
    return [[("✅ Выбрать этот вариант", f"d:choose_{index}:{did}:{attempt}")],
            [("🔁 Заново", f"d:redo:{did}:{attempt}")],
            [("📎 Вложения", f"d:media_open_{index}:{did}:{attempt}")],
            [("❌ Отклонить материал", f"d:del:{did}:{attempt}"), ("Закрыть", f"d:hide:{did}:{attempt}")]]


def strip_review_labels(text, draft):
    text = spaces.strip_review_workspace_heading(text)
    if not text.startswith("Модель: "):
        return text
    models = set(config()["models"])
    models.add(draft.get("selected_model"))
    models.update(option.get("model") for option in json.loads(draft.get("candidates") or "[]"))
    labels = {f"Модель: {model}" for model in models if model}
    while text:
        first, separator, rest = text.partition("\n")
        body = rest.lstrip("\r\n")
        if first.strip() not in labels or (separator and body == rest):
            break
        text = body
    return text


def config():
    profile, _ = _direct_setting()
    if profile:
        return {"enabled": True, "models": [profile]}
    with spaces.enter(None):
        return _config()


def _direct_setting() -> tuple[str, int]:
    import ops
    if not openai_direct.configured():
        return "", 0
    with spaces.enter(None):
        profile, revision = json.loads(ops.get_setting("openai_posts", '["",0]'))
    return profile, revision


def _config():
    import ops
    c = json.loads(ops.get_setting("model_comparison", '{"enabled":false,"models":[]}'))
    models = list(dict.fromkeys(name for name in c["models"] if name in BUDGET_MODELS))[:MAX_MODELS]
    if c["enabled"] and not models:
        models = [DEFAULT_MODEL if budget_provider() else PREVIOUS_DEFAULT_MODEL]
    if models != c["models"]:
        ops.set_setting("model_comparison", json.dumps({**c, "models": models}))
    if budget_provider() and not c.get("luna_migrated"):
        # Resolve older defaults at read time. A rollback can still read the original choice.
        models = list(dict.fromkeys(DEFAULT_MODEL if name == PREVIOUS_DEFAULT_MODEL else name for name in models))
    return {"enabled": c["enabled"], "models": models}


def _save_config(c):
    import ops
    with spaces.enter(None):
        ops.set_setting("model_comparison", json.dumps({**c, "luna_migrated": True}))


def is_menu_action(action):
    return action in ("compare", "compare_toggle", "compare_set", "compare_default", "compare_refresh",
                      "compare_pick", "models_set", "models_page", "models_save", "luna_reasoning",
                      "openai_model", "openai_set", "openai_off")


def _default_action(c):
    version = _direct_version(c, _direct_setting()[1])
    return f"m:compare_default:{version}"


def default_model():
    import core
    c = config()
    if c["enabled"] and c["models"]:
        return c["models"][0]
    model = core.MODEL
    if budget_provider() and model == PREVIOUS_DEFAULT_MODEL:
        return DEFAULT_MODEL
    return DEFAULT_MODEL if budget_provider() and model not in BUDGET_MODELS else model


def budget_provider():
    import core
    return core.PROVIDER == "openai" and core.env("LLM_BASE_URL").rstrip("/") == "https://api.aitunnel.ru/v1"


def luna_reasoning():
    import ops
    if budget_provider():
        with spaces.enter(None):
            if ops.get_setting("luna_reasoning") == "low":
                return "low"
    return "none"


def request_model(model=None):
    model = model or default_model()
    if model in openai_direct.PROFILES:
        return model
    return default_model() if budget_provider() and model not in BUDGET_MODELS else model


def draft_model(pinned):
    """При смене провайдера старый черновик не должен расходовать деньги на прежнем."""
    if not pinned:
        return ""
    direct, _ = _direct_setting()
    if pinned in openai_direct.PROFILES:
        return pinned if direct else ""
    return direct or request_model(pinned)


def display_model(model):
    if model in openai_direct.PROFILES:
        name, effort = openai_direct.PROFILES[model]
        return f"OpenAI · {openai_direct.MODELS[name]} · {effort}"
    return model


def draft_selection(post):
    """A single configured model needs no extra candidate-selection step."""
    options = post.options if isinstance(post, Options) else []
    return {"candidates": json.dumps(options if len(options) > 1 else [], ensure_ascii=False),
            "selected_model": options[0]["model"] if len(options) == 1 else ""}


def eligible(catalog):
    import core
    if not isinstance(catalog, dict):
        raise ValueError("Некорректный каталог")
    result = {}
    for name, info in catalog.items():
        if name not in BUDGET_MODELS or not isinstance(info, dict):
            continue
        modalities = info.get("modalities") or {}
        if (not isinstance(modalities, dict) or "text" not in (modalities.get("output") or [])
                or "text" not in (modalities.get("input") or [])):
            continue
        if core.env("LLM_VISION", "1") != "0" and "image" not in (modalities.get("input") or []):
            continue
        result[name] = info
    return result


def price(info):
    try:
        values = [float(info[key]) for key in ("prompt_cost", "completion_cost")]
        total = sum(values)
        return total if all(math.isfinite(v) and v >= 0 for v in [*values, total]) else math.inf
    except (KeyError, TypeError, ValueError):
        return math.inf


def select(catalog):
    usable = eligible(catalog)
    result = []
    for choices in ((DEFAULT_MODEL, PREVIOUS_DEFAULT_MODEL, "gpt-4o-mini"),
                    ("gemini-2.5-flash-lite", "gemini-3.1-flash-lite")):
        found = next((name for name in choices if name in usable), None)
        if found:
            result.append(found)
    # If a recommended model disappears, prefer a known lower tariff over an unknown one.
    rest = sorted((name for name in usable if name not in result), key=lambda name: (price(usable[name]), name))
    result += rest[:2 - len(result)]
    if len(result) != 2:
        raise ValueError("В каталоге недостаточно подходящих моделей")
    return result


async def fetch_catalog():
    import core
    if core.PROVIDER != "openai" or core.env("LLM_BASE_URL").rstrip("/") != "https://api.aitunnel.ru/v1":
        raise ValueError("Для выбора моделей настройте AITunnel: LLM_PROVIDER=openai и LLM_BASE_URL=https://api.aitunnel.ru/v1.")
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get("https://api.aitunnel.ru/public/aitunnel/models/chat")
        response.raise_for_status()
        catalog = eligible(response.json())
    if not catalog:
        raise ValueError("В каталоге нет моделей с нужной поддержкой текста и изображений.")
    return catalog


def picker_state():
    import core
    db = spaces.root().db if spaces.INSTALLED else core.db
    return dialog_state.PendingMap(db, "model_picker")


def _direct_version(c, revision):
    # Действия над провайдером устаревают и при смене выбранных моделей AITunnel.
    return hashlib.sha256(json.dumps([c, revision], sort_keys=True).encode()).hexdigest()[:16]


def _direct_menu(action, current):
    import ops
    parts = action.split(":")
    profile, revision = _direct_setting()
    version = _direct_version(current, revision)
    if not openai_direct.configured() or parts[-1] != version:
        return "Настройки изменились. Откройте выбор моделей заново.", view()[1]
    if parts[1] == "openai_model" and len(parts) == 4 and parts[2] in openai_direct.MODELS:
        model = parts[2]
        rows = []
        for effort, label in openai_direct.EFFORTS.items():
            choice = f"openai/{model}:{effort}"
            if choice in openai_direct.PROFILES:
                mark = "✅ " if profile == choice else ""
                rows.append([(f"{mark}{label} · {effort}", f"m:openai_set:{model}:{effort}:{version}")])
        rows.append([("← Отмена", "m:compare")])
        return (f"OpenAI · {openai_direct.MODELS[model]}\n\nВыберите уровень мышления для постов. "
                "Нажатие сразу сохранит модель и уровень для всех пространств. "
                "Чем выше уровень, тем дольше и дороже может быть ответ.", rows)
    if parts[1] == "openai_off" and len(parts) == 3 and profile:
        choice = ""
    elif parts[1] == "openai_set" and len(parts) == 5 and f"openai/{parts[2]}:{parts[3]}" in openai_direct.PROFILES:
        choice = f"openai/{parts[2]}:{parts[3]}"
    else:
        return "Неизвестная модель или уровень мышления.", view()[1]
    with spaces.enter(None):
        ops.set_setting("openai_posts", json.dumps([choice, revision + 1]))
    return view()


def view():
    c = config()
    models = c["models"] if c["enabled"] else []
    profile, revision = _direct_setting()
    text = "🤖 Модели генерации\nДля всех пространств\n\n"
    rows = []
    legacy = "AITunnel" if budget_provider() else "провайдер из .env"
    if profile:
        model, effort = openai_direct.PROFILES[profile]
        text += f"OpenAI · {openai_direct.MODELS[model]}\nМышление · {openai_direct.EFFORTS[effort]} ({effort})\nОдин запрос на пост."
    else:
        if openai_direct.configured():
            text += f"Сейчас используется {legacy}.\n"
        text += "\n".join(models) if models else f"По умолчанию — {default_model()}"
        if len(models) > 1:
            text += f"\n\nНа каждый материал уйдёт {len(models)} запроса. Каждая модель подготовит свой вариант поста."
        else:
            text += "\n\nОдин запрос на пост. Можно выбрать до четырёх моделей для сравнения."
        rows += [[("☑ Выбрать модели", "m:compare_pick")], [("⭐ Рекомендованная пара", "m:compare_refresh")]]
    if not profile and budget_provider():
        if luna_reasoning() == "low":
            text += "\n\nРассуждение Luna включено на уровне low."
            rows.append([("Выключить рассуждение Luna", "m:luna_reasoning:none")])
        else:
            text += "\n\nРассуждение Luna выключено."
            rows.append([("Включить рассуждение Luna", "m:luna_reasoning:low")])
    if models and not profile:
        rows.append([("Модель по умолчанию", _default_action(c))])
    if openai_direct.configured():
        version = _direct_version(c, revision)
        text += "\n\nДля прямого OpenAI выберите модель, затем уровень мышления. Прежние настройки сохранятся."
        for name, label in openai_direct.MODELS.items():
            mark = "✅ " if profile and openai_direct.PROFILES[profile][0] == name else ""
            rows.append([(f"{mark}OpenAI · {label}", f"m:openai_model:{name}:{version}")])
        if profile:
            rows.append([(f"↩ Вернуть {legacy}", f"m:openai_off:{version}")])
    elif budget_provider():
        text += "\n\nДля подключения OpenAI добавьте OPENAI_API_KEY в .env на сервере."
    if spaces.INSTALLED:
        rows.append([("← Обслуживание", "m:service")])
    return text, rows


def picker_view(state, notice=""):
    selected, names, token, revision = state["selected"], state["names"], state["token"], state["revision"]
    page = min(max(0, state["page"]), (len(names) - 1) // PAGE_SIZE)
    state["page"] = page
    text = f"☑ Модели для постов · выбрано {len(selected)} из 4"
    if selected:
        text += "\n" + "\n".join(selected) + "\n\nКаждая модель делает отдельный запрос на пост. Подтвердите выбор кнопкой «Сохранить»."
    else:
        text += "\nОтметьте хотя бы одну модель."
    if len(names) > PAGE_SIZE:
        text += f"\nСтраница {page + 1} из {(len(names) - 1) // PAGE_SIZE + 1}."
    rows = []
    for index in range(page * PAGE_SIZE, min((page + 1) * PAGE_SIZE, len(names))):
        name = names[index]
        marked = name in selected
        rows.append([(("☑ " if marked else "☐ ") + name[:70], f"m:models_set:{token}:{revision}:{index}:{0 if marked else 1}")])
    nav = []
    if page:
        nav.append(("← Назад", f"m:models_page:{token}:{revision}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < len(names):
        nav.append(("Далее →", f"m:models_page:{token}:{revision}:{page + 1}"))
    if nav:
        rows.append(nav)
    actions = [("✅ Сохранить", f"m:models_save:{token}:{revision}")] if selected else []
    rows.append([*actions, ("Отмена", "m:compare")])
    return (notice + "\n\n" if notice else "") + text, rows


async def menu(toggle=False, enabled=None, refresh=False, *, adapter=None, uid=None, action=None):
    async with resources.slot("comparison", 1):
        return await _menu(toggle, enabled, refresh, adapter=adapter, uid=uid, action=action)


async def _menu(toggle=False, enabled=None, refresh=False, *, adapter=None, uid=None, action=None):
    key = (adapter.name, str(uid)) if adapter is not None else ("max", str(uid))
    current = config()
    if action and action.startswith("m:openai_"):
        picker_state().pop(key, None)
        return _direct_menu(action, current)
    profile, direct_revision = _direct_setting()
    if profile:
        picker_state().pop(key, None)
        return view()
    previous = picker_state().get(key)
    if previous and (previous.get("policy") != POLICY_VERSION or previous.get("direct_revision") != direct_revision):
        picker_state().pop(key, None)
        previous = None
    if (enabled is True or action == "m:compare_pick") and previous and previous["before"] == current:
        return picker_view(previous)
    if action and action.startswith("m:models_"):
        return await _picker_action(key, previous, current, action.split(":"))
    picker_state().pop(key, None)
    if action in ("m:luna_reasoning:low", "m:luna_reasoning:none") and budget_provider():
        import ops
        with spaces.enter(None):
            ops.set_setting("luna_reasoning", action.rsplit(":", 1)[1])
        return view()
    if action and action.startswith("m:compare_default:"):
        if not current["enabled"] or action != _default_action(current):
            text, rows = view()
            return "Настройки уже изменились. Используйте актуальное меню.\n\n" + text, rows
        enabled = False
    if enabled is False or toggle and current["enabled"]:
        _save_config({**current, "enabled": False})
        return view()
    opening = refresh or enabled is True or toggle or action == "m:compare_pick"
    if not opening:
        return view()
    return await _open_picker(key, current, direct_revision, refresh)


async def _open_picker(key, current, direct_revision, refresh):
    try:
        catalog = await fetch_catalog()
        recommended = select(catalog) if len(catalog) >= 2 else list(catalog)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return ("Не удалось получить список подходящих моделей AITunnel. Настройки не изменены.",
                [[("Повторить", "m:compare_pick")], [("← К моделям", "m:compare")]])
    selected = recommended if refresh or not current["models"] else [name for name in current["models"] if name in catalog][:MAX_MODELS]
    ordered = list(dict.fromkeys([*recommended, *selected, *sorted(catalog)]))
    state = {"policy": POLICY_VERSION, "direct_revision": direct_revision, "token": secrets.token_urlsafe(8), "revision": 0, "names": ordered,
             "selected": selected, "page": 0, "before": current}
    picker_state()[key] = state
    return picker_view(state)


async def _picker_action(key, state, current, parts):
    if (not state or len(parts) < 4 or parts[2] != state["token"] or parts[3] != str(state["revision"])):
        return picker_view(state, "Эта кнопка устарела. Используйте текущий список.") if state else (
            "Этот список уже закрыт. Откройте выбор моделей заново.", view()[1])
    if current != state["before"]:
        picker_state().pop(key, None)
        return "Настройки уже изменены другим администратором. Откройте список заново.", view()[1]
    if parts[1] == "models_save" and len(parts) == 4:
        return await _save_picker(key, state)
    if len(parts) < 5 or not parts[4].isdecimal() or len(parts[4]) >= 8:
        return picker_view(state, "Неизвестное действие.")
    index = int(parts[4])
    if parts[1] == "models_page" and len(parts) == 5:
        state["page"] = index
    elif parts[1] == "models_set" and len(parts) == 6 and parts[5] in ("0", "1"):
        if index >= len(state["names"]):
            return picker_view(state, "Неизвестная модель.")
        name = state["names"][index]
        selected = state["selected"]
        if parts[5] == "1" and name not in selected:
            if len(selected) >= MAX_MODELS:
                return picker_view(state, "Можно выбрать не больше четырёх моделей.")
            selected.append(name)
        elif parts[5] == "0" and name in selected:
            selected.remove(name)
        state["revision"] += 1
    else:
        return picker_view(state, "Неизвестное действие.")
    result = picker_view(state)
    picker_state()[key] = state
    return result


async def _save_picker(key, state):
    if not 1 <= len(state["selected"]) <= MAX_MODELS:
        return picker_view(state, "Выберите хотя бы одну модель.")
    try:
        catalog = await fetch_catalog()
        if any(name not in catalog for name in state["selected"]):
            return picker_view(state, "Одна из моделей больше не доступна с нужными возможностями. Нажмите «Отмена» и откройте список заново.")
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return picker_view(state, "Не удалось проверить каталог. Выбор не сохранён; попробуйте позже.")
    if config() != state["before"]:
        picker_state().pop(key, None)
        return "Настройки изменились. Откройте список заново.", view()[1]
    _save_config({"enabled": True, "models": state["selected"]})
    picker_state().pop(key, None)
    text, rows = view()
    return "✅ Модели сохранены для всех пространств.\n\n" + text, rows
