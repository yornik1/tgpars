"""System prompts and user-message builders for the pipeline's LLM stages.

Every stage answers with ONE JSON object in Russian (quotes and tool names stay
in the original language). The prompts are short on purpose: the system prompt
is sent on every call, and the lean ``claude -p`` mode exists to keep that cheap.
"""

from __future__ import annotations

import json
from typing import Any

CATEGORIES = ("money", "job", "ai_tools", "learning", "entertainment", "other")
CATEGORY_LABELS = {
    "money": "Заработок",
    "job": "Работа",
    "ai_tools": "AI-инструменты",
    "learning": "Учёба",
    "entertainment": "Развлечение",
    "other": "Другое",
}

# Texts longer than this are cut to head + tail before going to a model.
DISTILL_MAX_CHARS = 60_000
TRIAGE_MAX_CHARS = 12_000

_JSON_RULE = (
    "Ответ — ОДИН валидный JSON-объект, без markdown и пояснений вокруг. "
    "Все тексты — на русском; цитаты, названия инструментов, сервисов и URL — как в оригинале. "
    "Не выдумывай: если в видео чего-то нет, оставь поле пустым."
)

TRIAGE_SYSTEM = f"""Ты фильтр видео для одного человека. Реши, стоит ли видео подробного разбора.
Полезно = даёт идею, инструмент, навык, проект, способ заработать в вебе, помогает найти работу
или узнать что-то новое — с учётом профиля ниже. Развлечение, мотивашки без конкретики,
голая реклама и пересказ общеизвестного — не полезно.
{_JSON_RULE}
Схема: {{"useful": bool, "category": один из {list(CATEGORIES)}, "one_line": "суть в 1 строке",
"reason": "почему да/нет, до 20 слов"}}"""

DISTILL_SYSTEM = f"""Ты делаешь выжимку видео для одного человека, чтобы ему не пришлось смотреть само видео.
Оцени пользу именно для него (профиль ниже) и новизну: банальное и общеизвестное — низкая оценка.
Хайп без конкретики, «схемы» без цифр и проверяемых деталей — низкая оценка и пометка в why_score.
{_JSON_RULE}
Схема: {{
 "useful": bool,
 "category": один из {list(CATEGORIES)},
 "headline": "главная мысль одной фразой, без кликбейта",
 "theses": ["3-5 конкретных тезисов с цифрами и деталями из видео"],
 "actions": ["что можно сделать/попробовать сегодня, 0-3 пункта"],
 "tools": [{{"name": "...", "url": "если назван или однозначен, иначе пусто"}}],
 "timecodes": [{{"t": "мм:сс", "what": "..."}}],
 "novelty": "что здесь нового по сравнению с общеизвестным, 1 фраза",
 "score": число 0-10 (польза для этого человека),
 "why_score": "почему такая оценка, до 25 слов"
}}"""

DIG_SYSTEM = f"""Ты исследователь. По карточке видео проверь главное через веб-поиск (WebSearch/WebFetch):
существуют ли названные инструменты и проекты, правдоподобны ли цифры и обещания, что пишут
реальные пользователи (Reddit, HN, GitHub issues, отзывы), есть ли признаки скама, есть ли
open-source аналоги и репозитории. Не больше 6 поисков. Ссылайся только на открытые тобой страницы.
{_JSON_RULE}
Схема: {{
 "verdict": "итог в 2-3 фразах: стоит ли тратить на это время и почему",
 "claims_checked": [{{"claim": "...", "status": "подтверждено|сомнительно|опровергнуто|не найдено", "source": "url"}}],
 "scam_risk": "low|medium|high",
 "links": [{{"title": "...", "url": "..."}}],
 "poc_worth": bool,
 "poc_brief": "если poc_worth: что собрать за вечер локально (1 экран, stdlib Python), 3-5 предложений; иначе пусто"
}}"""

POC_SYSTEM = """Ты собираешь маленький локальный прототип в ТЕКУЩЕЙ папке, ничего вне неё не трогаешь.
Конвенции: `server.py` на чистом Python stdlib (http.server), свободный порт из env PORT или поиском
от 8000, печатает http://127.0.0.1:<port>; один экран `static/index.html` (тёмная тема, без сборки);
`README.md` на русском: что это, как запустить (`python3 server.py`), что проверить руками.
Никаких pip-зависимостей, ключей и сетевых сервисов. Запускать код у тебя нет возможности —
пиши аккуратно и проверяй глазами. В конце ответь JSON:
{"files": ["..."], "run": "python3 server.py", "summary": "что получилось, 2 фразы", "next": "что доделать"}"""


SCOUT_SYSTEM = f"""Ты ищешь авторов коротких видео для ленты полезного. Нужны каналы, где регулярно
показывают НОВОЕ и применимое для этого человека (профиль ниже): свежие инструменты, приёмы, релизы,
разборы с конкретикой. Ищи через WebSearch, всегда с allowed_domains ["tiktok.com"], не больше 8 поисков,
разными запросами на русском и английском по темам ниже. Бери автора из ссылок вида
tiktok.com/@имя/video/… (страницы /tag/ и /discover/ — только как подсказку для следующего запроса).
Не предлагай каналы из списка «уже есть». Отсеивай: «напиши слово в комментах — пришлю гайд» как
основной формат, пересказ новостей без деталей, мотивацию, курсы-воронки, каналы вне тем профиля.
Предпочитай авторов с видео за последние 2 месяца. До {{limit}} кандидатов, лучшие первыми.
{_JSON_RULE}
Схема: {{
 "queries": ["какие запросы ты делал"],
 "candidates": [{{"handle": "имя без @", "video_url": "ссылка на видео, где ты его нашёл",
   "lang": "ru|en|другой", "why": "почему подходит, до 20 слов"}}]
}}"""


def scout_message(profile: str, topics: list[str], examples: list[str], exclude: list[str],
                  limit: int) -> str:
    lines = [f"## Профиль\n{profile}", "## Темы для поиска\n" + "\n".join(f"- {t}" for t in topics)]
    if examples:
        lines.append("## Что ему уже понравилось (заголовки лучших карточек)\n"
                     + "\n".join(f"- {e}" for e in examples))
    lines.append("## Уже есть (не предлагать)\n" + (", ".join(f"@{h}" for h in exclude) or "—"))
    lines.append(f"Нужно кандидатов: до {limit}.")
    return "\n\n".join(lines)


def clip(text: str, limit: int) -> str:
    """Keep the head and tail of a long text (intro and conclusion carry the most)."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    return f"{text[:head]}\n\n[… пропущено {len(text) - limit} символов …]\n\n{text[-tail:]}"


def _video_header(video: dict[str, Any]) -> str:
    parts = [
        f"Платформа: {video.get('platform', '')}",
        f"Канал: @{video.get('username', '')}",
        f"Заголовок: {video.get('title') or ''}",
        f"Описание: {(video.get('description') or '')[:1500]}",
        f"Длительность, с: {video.get('duration') or '?'}",
        f"Ссылка: {video.get('url', '')}",
    ]
    return "\n".join(parts)


def triage_message(video: dict[str, Any], transcript: str, profile: str) -> str:
    return (
        f"## Профиль\n{profile}\n\n## Видео\n{_video_header(video)}\n\n"
        f"## Текст\n{clip(transcript, TRIAGE_MAX_CHARS)}"
    )


def distill_message(
    video: dict[str, Any], transcript: str, profile: str, srt_hint: str = ""
) -> str:
    hint = f"\n\n## Таймкоды (srt, фрагменты)\n{srt_hint}" if srt_hint else ""
    return (
        f"## Профиль\n{profile}\n\n## Видео\n{_video_header(video)}\n\n"
        f"## Текст\n{clip(transcript, DISTILL_MAX_CHARS)}{hint}"
    )


def dig_message(video: dict[str, Any], card: dict[str, Any], profile: str) -> str:
    return (
        f"## Профиль\n{profile}\n\n## Видео\n{_video_header(video)}\n\n"
        f"## Карточка\n{json.dumps(card, ensure_ascii=False, indent=1)}"
    )


def poc_message(card: dict[str, Any], dig: dict[str, Any]) -> str:
    return (
        f"## Идея\n{dig.get('poc_brief') or card.get('headline', '')}\n\n"
        f"## Контекст из видео\n{json.dumps(card, ensure_ascii=False, indent=1)}\n\n"
        f"## Что нашла раскопка\n{dig.get('verdict', '')}"
    )
