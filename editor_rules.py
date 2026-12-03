"""Bounded active editorial rules for generation and learning."""
import json
import time

import command_context

ACTIVE_COUNT = 30
ACTIVE_CHARS = 12000
RULE_CHARS = 1000
PROMPT_CHARS = 3000
STALE = "Эта кнопка устарела. Используйте обновлённый список правил."
_PROMPT_KEY = "common_editor_prompt"
_YUMA_PROMPT = """Ты — опытный мастер-моторист и диагност цеха «ЮМА» (механообработка двигателей и ремонт дизельной топливной аппаратуры). Твоя задача — написать короткий, живой пост для Telegram-канала на основе приложенного фото/видео и краткой заметки от мастера.

ПРАВИЛА СТИЛЯ:
1. Пиши от первого лица множественного числа («мы», «расточили», «проверили», «поставили на стенд») простым, живым языком профессионала. Никакого канцелярита и отчётного тона.
2. Объём — строго 2–4 коротких предложения (250–450 знаков). Не растягивай текст, если исходное описание короткое.
3. Опирайся на фото/видео: можешь отметить реальные визуальные детали (сильный нагар, состояние плоскости, тип блока или стенда), но НЕ выдумывай технические характеристики, марки авто или поломки, которых нет в заметке мастера.
4. Структура поста:
   - Что в работе (деталь/узел и задача).
   - Суть проблемы или технический нюанс (почему сломалось или зачем делаем именно так).
   - Короткий практический вывод (по желанию, без воды).

СТРОГИЕ ЗАПРЕТЫ:
- Не используй пассивный залог и бюрократические штампы: «выполнена работа по», «проведена диагностика», «осуществлён ремонт», «целесообразность», «дальнейшая эксплуатация».
- Не пиши банальности и самохвальство: «работа выполнена качественно и с высокой точностью», «специалисты всегда готовы помочь», «современное оборудование позволяет».
- Не читай мораль и не делай капитанских выводов в конце: «это классический пример износа», «такая работа показывает, насколько важно следить за...».
- Не повторяй одни и те же слова в соседних предложениях.
- Максимум 1 уместный эмодзи на весь пост (или вообще без них). Не ставь связки 🔧⚙️ в конце."""


def table(common: bool) -> str:
    return "common_rules" if common else "rules"


def _database(common: bool):
    import core
    import spaces

    return spaces.root().db if common and spaces.INSTALLED else core.db


def _mode_key(common: bool) -> str:
    return "common_editor_rules_mode" if common else "editor_rules_mode"


def mode(common: bool = False) -> tuple[bool, int]:
    row = _database(common).execute("SELECT value FROM settings WHERE key=?", (_mode_key(common),)).fetchone()
    if row is None:
        return True, 0
    enabled, revision = json.loads(row[0])
    return enabled, revision


def set_mode(enabled: bool, revision: int, common: bool = False) -> str:
    import core

    def save():
        current, latest = mode(common)
        if revision != latest or current == enabled:
            return STALE
        core.db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                        (_mode_key(common), json.dumps([enabled, revision + 1])))
        return "Правила стиля включены." if enabled else "Правила стиля отключены."

    return command_context.mutate("editor_rules_mode", save)


def set_rule(rule_id: int, enabled: bool, revision: int, common: bool = False) -> str:
    import core

    def save():
        changed = core.db.execute(
            f"UPDATE {table(common)} SET enabled=?, revision=revision+1 WHERE id=? AND revision=? AND enabled!=?",
            (enabled, rule_id, revision, enabled),
        ).rowcount
        if not changed:
            return STALE
        return "Правило включено." if enabled else "Правило отключено."

    return command_context.mutate("editor_rule_state", save)


def active(common: bool = False) -> list[str]:
    if not mode(common)[0]:
        return []
    rows = _database(common).execute(
        f"SELECT text FROM {table(common)} WHERE enabled=1 ORDER BY id DESC LIMIT ?", (ACTIVE_COUNT,),
    ).fetchall()
    result = []
    remaining = ACTIVE_CHARS
    for row in rows:
        text = row[0][:RULE_CHARS]
        if len(text) > remaining:
            break
        result.append(text)
        remaining -= len(text)
    return result[::-1]


def common_prompt() -> tuple[str, bool, int]:
    row = _database(True).execute("SELECT value FROM settings WHERE key=?", (_PROMPT_KEY,)).fetchone()
    if row is None:
        return _YUMA_PROMPT, True, 0
    text, enabled, revision = json.loads(row[0])
    return text, enabled, revision


def save_common_prompt(revision: int, *, text: str | None = None, enabled: bool | None = None) -> str:
    if text is not None:
        text = text.strip()
        if not text or len(text.encode("utf-16-le")) // 2 > PROMPT_CHARS:
            return f"Пришлите текст промпта от 1 до {PROMPT_CHARS} знаков."

    def save():
        current_text, current_enabled, latest = common_prompt()
        if revision != latest:
            return "Промпт уже изменился. Откройте его заново."
        value = (current_text if text is None else text, current_enabled if enabled is None else enabled, latest + 1)
        _database(True).execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                               (_PROMPT_KEY, json.dumps(value, ensure_ascii=False)))
        if text is not None:
            return "✅ Промпт сохранён."
        return "Промпт включён." if enabled else "Промпт отключён."

    return command_context.mutate("common_editor_prompt", save)


def add(text: str, operation: str = "rule_add", *, common: bool = False) -> str:
    import core
    text = text.strip()
    if not text or len(text.encode("utf-16-le")) // 2 > RULE_CHARS:
        return "Пришлите правило от 1 до 1000 знаков."
    def insert():
        if core.db.execute(f"SELECT 1 FROM {table(common)} WHERE text=?", (text,)).fetchone():
            return "Это правило уже сохранено."
        core.db.execute(f"INSERT INTO {table(common)}(text,created) VALUES(?,?)", (text, time.time()))
        return "✅ Правило добавлено."
    return command_context.mutate(operation, insert)
