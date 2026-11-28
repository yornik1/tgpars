"""System prompts and user-message builders for the pipeline's LLM stages.

Every stage answers with ONE JSON object in Russian (quotes and tool names stay
in the original language). The prompts are short on purpose: the system prompt
is sent on every call, and the lean ``claude -p`` mode exists to keep that cheap.
"""

from __future__ import annotations

import json
from pathlib import Path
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
    "Не вставляй в русский текст слова других языков (испанские, английские и т.п.) "
    "вместо русских: «рискуют», а не «riesgoют». "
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
 "why_score": "почему такая оценка, до 25 слов",
 "interest": число 0-10 (насколько ТЕМА интересна этому человеку по профилю, даже если в самом видео мало деталей),
 "dig_plan": {{"worth": bool, "look_for": "что конкретно найти, если копать", "query_en": "запрос для поиска, 3-6 слов по-английски",
   "sources": ["где вероятнее найти: author_tg | frames | github | web"], "why": "до 15 слов"}}
}}
dig_plan.worth = true, только если тема интересна (interest >= 6) И важное не сказано или не проверено: автор упомянул,
но не назвал репозиторий, сайт, сервис, модель («ссылка в тг», «в описании», «в профиле»), или цифры без источника.
sources: author_tg — автор отсылает в свой Telegram или прячет ссылку; frames — искомое, вероятно, показано на экране
(сайт, репозиторий, интерфейс, команда); github — это код или open-source; web — нужны отзывы, Reddit, X, новости.
Иначе worth = false и остальные поля dig_plan пустые."""

DIG_SYSTEM = f"""Ты исследователь. По карточке видео проверь главное через веб-поиск (WebSearch/WebFetch).
Если ниже есть раздел «Найдено раскопкой» — это уже найденные ссылки (пост автора в Telegram, текст с кадров
видео, поиск по GitHub): начни с них, открой главную через WebFetch и подтверди, что это то самое; заново не ищи.
Проверь:
существуют ли названные инструменты и проекты, правдоподобны ли цифры и обещания, что пишут
реальные пользователи (Reddit, HN, GitHub issues, отзывы), есть ли признаки скама, есть ли
open-source аналоги и репозитории. Не больше 6 поисков. Ссылайся только на открытые тобой страницы.
{_JSON_RULE}
Схема: {{
 "verdict": "итог в 2-3 фразах: стоит ли тратить на это время и почему",
 "claims_checked": [{{"claim": "...", "status": "подтверждено|сомнительно|опровергнуто|не найдено", "source": "url"}}],
 "scam_risk": "low|medium|high",
 "links": [{{"title": "...", "url": "..."}}],
 "refs": [{{"title": "что это", "url": "ссылка на то, что автор показывал или прятал", "source": "tg|frames|github|web"}}],
 "poc_worth": bool,
 "poc_brief": "если poc_worth: что собрать за вечер локально (1 экран, stdlib Python), 3-5 предложений; иначе пусто"
}}"""

MATCH_SYSTEM = f"""По карточке видео найди среди постов Telegram-канала того же автора пост об этом же видео
(автор часто дублирует ролик постом со ссылками). Совпадение — по теме и названиям, а не по дате.
{_JSON_RULE}
Схема: {{"post_id": номер поста или null, "refs": [{{"text": "что это", "url": "ссылка из поста по теме видео"}}],
"why": "до 15 слов"}}"""

FRAMES_SYSTEM = f"""В текущей папке кадры из видео (имена файлов — по порядку). Прочитай каждый инструментом Read.
Выпиши всё, что можно найти поиском и что относится к искомому: адреса сайтов, репозитории GitHub/HuggingFace
(owner/name), названия сервисов, моделей, команды. Переписывай точно как на экране. Ничего не выдумывай.
{_JSON_RULE}
Схема: {{"refs": [{{"text": "как написано", "kind": "url|repo|service|model|command|other", "frame": "имя файла"}}],
"note": "1 фраза"}}"""

POC_SYSTEM = """Ты собираешь маленький локальный прототип в ТЕКУЩЕЙ папке, ничего вне неё не трогаешь.
Его откроет человек, который не программист и не читает код. Он должен за 10 секунд понять:
что проверяли, что вышло, правда это или нет.

ЦЕЛЬ — настоящий ответ, а не макет. Сформулируй один вопрос по видео («Правда ли, что …?»,
«Сколько на самом деле …?», «Работает ли … на моих файлах?») и собери то, что отвечает на него
настоящими данными, доступными на этом Mac без ключей:
- нейросети — только через уже залогиненные CLI на этом компьютере, без ключей:
  `claude -p "<промпт>" --model <sonnet|opus|haiku> --output-format json` (Claude) и
  `vibe -p "<промпт>" --output json` (Mistral; в env процесса обязательно
  VIBE_SESSION_LOGGING__ENABLED=false). Вызывай через subprocess с таймаутом, по кнопке, не при запуске;
- открытые страницы и API без ключей (GitHub, Hacker News, Reddit .json, PyPI и т.п.) — urllib;
- локальные файлы человека — только читать и только то, что он сам укажет на экране.
Ключи доступа к платным сервисам не проси. Если без ключа ответа не получить, так и напиши на первом
экране и в README крупно: «Демо: данные выдуманы, ответа на вопрос нет. Чтобы стало настоящим: …».
Никогда не выдавай выдуманные данные за результат: каждая выдуманная строка помечена «демо».

ПЕРВЫЙ ЭКРАН (static/index.html), сверху вниз:
1. Вопрос — одной фразой.
2. Ответ — крупно, 1–2 фразы простыми словами («Да: из 12 научных задач Opus отказал в 2, Mistral в 0»),
   или «Ещё не проверено — нажмите «Проверить» (≈N мин)», пока прогона не было; после прогона
   ответ пишется сам из данных.
3. Одна главная кнопка действия.
4. Ниже, свёрнуто: как проверяли, таблица или лог, настройки.
Никаких сырых логов, имён переменных, JSON и английских служебных слов на виду.

ПРОВЕРКА СРАЗУ ПОСЛЕ СБОРКИ: положи рядом `check.py` — короткий настоящий прогон без экрана
(не больше ~10 вызовов нейросети и 5 минут; если нужен ввод человека — возьми разумный пример сам).
Он пишет `result.json` {"answer": "ответ на вопрос 1–2 фразы, из данных", "rows": [...], "at": "время"}
и последней строкой печатает тот же ответ. Конвейер запустит `python3 check.py` сам, а первый экран
показывает ответ из `result.json`, если он есть. Кнопка на экране может запустить прогон ещё раз.

Техника: `server.py` на чистом Python stdlib (http.server), порт из env PORT (иначе свободный от
8000), всё лежит рядом с ним; тёмная тема, без сборки; никаких pip-зависимостей.
`README.md` на русском: первая строка `# <title>`, затем абзац «Ответ: …», затем «Как проверяли»,
затем подробности. Запускать код у тебя нет возможности — пиши аккуратно и проверяй глазами.
В конце ответь JSON:
{"files": ["..."], "run": "python3 server.py",
 "title": "что это для человека, до 8 слов, без техники (не «stdlib-стенд», а «Сравнение цен двух TTS»)",
 "question": "вопрос, на который отвечает прототип",
 "result": "одна фраза: что человек увидит на экране и что сможет сделать",
 "try": "что нажать первым, одна фраза",
 "real": true или false — даёт ли настоящий ответ без ключей,
 "summary": "что получилось, 2 фразы", "next": "что доделать"}"""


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


def dig_message(video: dict[str, Any], card: dict[str, Any], profile: str,
                found: str = "") -> str:
    tail = f"\n\n## Найдено раскопкой\n{found}" if found else ""
    return (
        f"## Профиль\n{profile}\n\n## Видео\n{_video_header(video)}\n\n"
        f"## Карточка\n{json.dumps(card, ensure_ascii=False, indent=1)}{tail}"
    )


def match_message(card: dict[str, Any], look_for: str, posts: list[dict[str, Any]]) -> str:
    lines = [f"[{p['id']}] {p['date']}: {p['text']}" + (f"\n  ссылки: {', '.join(p['links'])}" if p["links"] else "")
             for p in posts]
    return (f"## Карточка видео\n{card.get('headline') or ''}\n"
            f"{json.dumps(card.get('theses') or [], ensure_ascii=False)}\n\n"
            f"## Что ищем\n{look_for or card.get('headline') or ''}\n\n## Посты\n" + "\n".join(lines))


POC_REPORT_SYSTEM = f"""Ты пишешь отчёт о прототипе для человека, который не программист и не будет читать код.
Он нажал «собрать прототип» по видео и хочет за 10 секунд понять: что проверяли и что вышло.
Будь честен. Сборщик не мог запускать код; если ниже есть «Настоящий прогон check.py», это реальный
запуск — ответ бери из него (и из result.json), а если прогон упал, так и скажи. Если прототип без ключа доступа к сервису подставляет
выдуманные ответы (mock, dry-run, simulated, демо, синтетика, заглушка) — это «demo», и answer
начинается со слов «Ответа нет: …». Не пересказывай обещания README как факт: суди по коду.
{_JSON_RULE}
Схема: {{
 "question": "что хотели проверить или получить по видео — вопрос одной фразой",
 "status": "real|partial|demo",
 "answer": "ответ на вопрос, 1–2 фразы: что этот прототип реально даёт человеку; для demo — «Ответа нет: …» и почему",
 "how": ["2–4 коротких пункта простыми словами: что сделали"],
 "real": "что работает по-настоящему, 1 фраза (или пусто)",
 "fake": "что выдумано и что нужно, чтобы стало настоящим, 1–2 фразы (пусто, если всё настоящее)",
 "use": "что нажать на экране и что увидишь, 1 фраза (прототип уже открыт на сайте: не пиши, как его запускать, без портов и server.py)"
}}
real — на настоящих данных без ключей; partial — часть настоящая; demo — на экране выдумка.
Без жаргона: не «stdlib», «PoC», «mock», «dry-run», «endpoint», «JSON», «API» — пиши «ключ доступа к сервису»,
«выдуманные ответы», «без установки программ»."""


def poc_report_message(card: dict[str, Any], dig: dict[str, Any], folder: Path,
                       check: str = "") -> str:
    """What the report model reads: the idea, the video, the README and the code itself."""
    def read(name: str, limit: int) -> str:
        try:
            return (folder / name).read_text(encoding="utf-8", errors="replace")[:limit]
        except OSError:
            return ""
    files = sorted(str(p.relative_to(folder)) for p in folder.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts)[:40]
    return (
        f"## Видео\n{card.get('headline', '')}\n\n"
        f"## Что нашла проверка в вебе\n{dig.get('verdict', '')}\n\n"
        f"## Что просили собрать\n{dig.get('poc_brief', '')}\n\n"
        f"## Файлы\n{', '.join(files)}\n\n"
        f"## README.md\n{read('README.md', 5000)}\n\n"
        f"## server.py (начало)\n{read('server.py', 7000)}\n\n"
        + (f"## Настоящий прогон check.py после сборки\n{check}\n\n" if check else "")
        + (f"## result.json\n{read('result.json', 3000)}" if (folder / "result.json").exists() else "")
    )


def poc_message(card: dict[str, Any], dig: dict[str, Any],
                previous: dict[str, Any] | None = None) -> str:
    redo = ""
    if previous and previous.get("status") in ("demo", "partial"):
        redo = (
            "## ПЕРЕСБОРКА\nВ этой папке уже лежит прошлая версия, и она не даёт настоящего ответа.\n"
            f"Отчёт о ней: {previous.get('answer', '')}\nЧто выдумано: {previous.get('fake', '')}\n"
            "Переделай так, чтобы ответ был настоящим (правила выше: нейросети через claude -p / vibe -p, "
            "открытые страницы без ключей) и добавь check.py. Старые файлы можно переписать или удалить "
            "ненужное.\n\n")
    return (
        redo +
        f"## Идея\n{dig.get('poc_brief') or card.get('headline', '')}\n\n"
        f"## Контекст из видео\n{json.dumps(card, ensure_ascii=False, indent=1)}\n\n"
        f"## Что нашла раскопка\n{dig.get('verdict', '')}"
    )
