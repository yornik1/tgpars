"""Fact-check of one claim with the judge role and web tools."""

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
подтверждают или опровергают. Если источников меньше двух, ставь "unverified".
- "unverified": проверка проведена, но надёжных источников нет или они противоречат друг другу.

Правила:
- Видео, из которого взято утверждение, и его перепосты/пересказы источником НЕ являются.
- Для прогнозов: срок наступил — проверь, сбылось ли; не наступил — "pending".
- "note" — 1–2 предложения: что именно ты нашёл (факты, цифры, даты), а не пересказ утверждения.
- В "evidence" каждый источник: реальный url, заголовок, короткая выдержка и пояснение, что \
она доказывает. Для "pending" и "unfalsifiable" evidence может быть пустым.

Ответ: ТОЛЬКО JSON-объект без пояснений:
{"status":"confirmed|refuted|unfalsifiable|pending|unverified","note":"...","evidence":[{"url":"...","title":"...","quote":"...","note":"..."}]}
"""

SELF_REFERENCE_NOTE = (
    "Это утверждение о том, что автор говорил или предсказывал раньше. Ты не видишь архив "
    "автора. Ответь \"unverified\", если публичные источники не решают вопрос сами по себе."
)


class EvidenceOut(BaseModel):
    url: str | None = None
    title: str | None = None
    quote: str | None = None
    note: str | None = None


class CheckOut(BaseModel):
    status: Literal["confirmed", "refuted", "unfalsifiable", "pending", "unverified"]
    note: str = ""
    evidence: list[EvidenceOut] = []


def apply_source_rule(status: str, evidence: list[EvidenceOut]) -> str:
    """confirmed/refuted need at least two evidence items with a URL, else unverified."""
    if status in ("confirmed", "refuted"):
        with_url = [e for e in evidence if e.url and e.url.strip()]
        if len(with_url) < MIN_SOURCES:
            return "unverified"
    return status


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
        video = session.get(Video, claim.video_id)
        prompt = build_prompt(claim, video)
        claim.status = "checking"
        session.commit()
    result = llm.run(
        sessions, "judge", SYSTEM_PROMPT, prompt, CheckOut, job_id=job_id,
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
    status = apply_source_rule(out.status, out.evidence)
    note = out.note.strip()
    if status != out.status:
        note = f"{note} (источников меньше двух: статус понижен до unverified)".strip()
    with sessions() as session:
        session.execute(delete(Evidence).where(Evidence.claim_id == claim_id))
        for ev in out.evidence:
            if ev.url or ev.quote:
                session.add(Evidence(claim_id=claim_id, kind="web", url=ev.url, title=ev.title,
                                     quote=ev.quote, note=ev.note))
        row = session.get(Claim, claim_id)
        row.status = status
        row.verdict_note = note
        row.checked_at = datetime.now(UTC)
        session.commit()
    return CheckOutcome(status, note, out.evidence, result.tokens_in, result.tokens_out)


class CheckFailed(RuntimeError):
    system_error: bool = False
