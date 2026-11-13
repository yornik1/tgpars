"""Fact-check of one claim with the checker role and web tools."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import delete
from sqlalchemy.orm import sessionmaker

from . import llm
from .models import Claim, Evidence, Video

MIN_SOURCES = 2
CHECK_TOOLS = ("WebSearch", "WebFetch")

SYSTEM_PROMPT = """\
Ты проверяешь одно утверждение из видео по открытым источникам. У тебя есть WebSearch и \
WebFetch. Отвечай по-русски.

Статусы:
- "pending": это прогноз, срок которого ещё не наступил (сравни срок с сегодняшней датой). \
Поиск в этом случае не нужен.
- "unfalsifiable": нет возможного наблюдения, которое могло бы опровергнуть утверждение \
(слишком расплывчато, без условия и срока).
- "confirmed" или "refuted": только если нашёл минимум два независимых источника, которые \
подтверждают или опровергают, и хотя бы одну из этих страниц ОТКРЫЛ через WebFetch. \
Иначе ставь "unverified".
- "unverified": проверка проведена, но надёжных источников нет или они противоречат друг другу.

Правила:
- Видео, из которого взято утверждение, и его перепосты/пересказы источником НЕ являются.
- Для прогнозов: срок наступил — обязательно найди, что произошло на самом деле, и сравни; \
не наступил — "pending".
- Открой через WebFetch хотя бы одну страницу, на которую ссылаешься, и цитируй текст самой \
страницы, а не сниппет из поиска.
- "note" — 1–2 предложения: что именно ты нашёл (факты, цифры, даты), а не пересказ утверждения.
- В "evidence" каждый источник: реальный url, заголовок, короткая выдержка, пояснение, что она \
доказывает, и "seen": "page", если ты открыл страницу и цитируешь её, или "snippet", если видел \
её только в результатах поиска. Для "pending" и "unfalsifiable" evidence может быть пустым.

Ответ: ТОЛЬКО JSON-объект без пояснений:
{"status":"confirmed|refuted|unfalsifiable|pending|unverified","note":"...","evidence":[{"url":"...","title":"...","quote":"...","note":"...","seen":"page|snippet"}]}
"""

SELF_REFERENCE_NOTE = (
    "Это утверждение о том, что автор говорил или предсказывал раньше. Архив автора НЕ ищи. "
    "Проверь только, задокументировано ли публично описанное им событие или высказывание; "
    "если нет, ответь \"unverified\"."
)


class EvidenceOut(BaseModel):
    url: str | None = None
    title: str | None = None
    quote: str | None = None
    note: str | None = None
    seen: str = "snippet"  # "page" = the model opened the page; anything else counts as a snippet


class CheckOut(BaseModel):
    status: Literal["confirmed", "refuted", "unfalsifiable", "pending", "unverified"]
    note: str = ""
    evidence: list[EvidenceOut] = []


def downgrade_reason(status: str, evidence: list[EvidenceOut]) -> str | None:
    """Why confirmed/refuted must become unverified, or None when the evidence is enough."""
    if status not in ("confirmed", "refuted"):
        return None
    with_url = [e for e in evidence if e.url and e.url.strip()]
    if len(with_url) < MIN_SOURCES:
        return "источников меньше двух"
    if not any(e.seen == "page" for e in with_url):
        return "ни одна страница не была открыта, только сниппеты поиска"
    return None


def apply_source_rule(status: str, evidence: list[EvidenceOut]) -> str:
    """confirmed/refuted need two sources with a URL, one of them an opened page, else unverified."""
    return "unverified" if downgrade_reason(status, evidence) else status


def build_prompt(claim: Claim, video: Video | None, today: datetime | None = None) -> str:
    today_s = (today or datetime.now(UTC)).date().isoformat()
    if video is not None and video.published_at is not None:
        published = f"Дата публикации видео: {video.published_at.date().isoformat()}."
    else:
        published = (
            f"Дата публикации видео неизвестна: считай, что видео свежее, опубликовано около {today_s}."
        )
    parts = [
        f"Сегодня: {today_s}.",
        published,
        f"Утверждение: {claim.text}",
        f"Дословная цитата из видео: «{claim.quote}»",
        f"Тип: {claim.type}.",
    ]
    if claim.due:
        parts.append(f"Срок, названный автором: {claim.due}.")
    if claim.how_to_check:
        parts.append(f"Как проверять: {claim.how_to_check}")
    if claim.type == "prediction" and claim.due and claim.due <= today_s:
        parts.append("Срок уже наступил: найди, что произошло на самом деле.")
    if claim.type == "self_reference":
        parts.append(SELF_REFERENCE_NOTE)
    return "\n".join(parts)


@dataclass
class CheckOutcome:
    status: str
    note: str
    evidence: list[EvidenceOut]
    tokens_in: int
    tokens_out: int
    system_error: bool = False


def check_claim(
    sessions: sessionmaker,
    claim_id: int,
    *,
    job_id: int | None = None,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> CheckOutcome:
    """Check one claim and store the verdict. Raises RuntimeError when the model call fails
    (the claim goes back to ``unchecked``); the ``system_error`` flag is on the exception."""
    with sessions() as session:
        claim = session.get(Claim, claim_id)
        if claim is None:
            raise ValueError(f"unknown claim {claim_id}")
        if claim.origin == "news":
            raise CheckFailed(f"claim {claim_id} is a news item the host only read aloud, "
                              "not his take: it is not checked")
        if not claim.checkable:
            raise CheckFailed(f"claim {claim_id} is not checkable")
        video = session.get(Video, claim.video_id)
        prompt = build_prompt(claim, video)
        claim.status = "checking"
        session.commit()
    result = llm.run(
        sessions, "checker", SYSTEM_PROMPT, prompt, CheckOut, job_id=job_id,
        tools=CHECK_TOOLS, max_turns=8, timeout=600, adapters=adapters, config=config,
    )
    if not result.ok or not isinstance(result.data, CheckOut):
        with sessions() as session:
            session.get(Claim, claim_id).status = "unchecked"
            session.commit()
        err = CheckFailed(result.error or "check failed")
        err.system_error = result.system_error
        raise err
    out = result.data
    reason = downgrade_reason(out.status, out.evidence)
    status = "unverified" if reason else out.status
    note = out.note.strip()
    if reason:
        note = f"{note} ({reason}: статус {out.status} понижен до unverified)".strip()
    with sessions() as session:
        session.execute(delete(Evidence).where(Evidence.claim_id == claim_id))
        for ev in out.evidence:
            if ev.url or ev.quote:
                kind = "web_page" if ev.seen == "page" else "web_snippet"
                session.add(Evidence(claim_id=claim_id, kind=kind, url=ev.url, title=ev.title,
                                     quote=ev.quote, note=ev.note))
        row = session.get(Claim, claim_id)
        row.status = status
        row.verdict_note = note
        row.checked_at = datetime.now(UTC)
        session.commit()
    return CheckOutcome(status, note, out.evidence, result.tokens_in, result.tokens_out)


class CheckFailed(RuntimeError):
    system_error: bool = False
