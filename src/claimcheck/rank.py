"""Rank stage: one planner call weighs the takes of one video and marks the key ones."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from . import llm
from .extract import format_ts
from .models import Claim, Video

MAX_TAKES = 120
MAX_KEY = 12

SYSTEM_PROMPT = """\
Ты редактор, который взвешивает тейки (утверждения) блогера из одного видео, чтобы решить, какие \
проверять в первую очередь. Отвечай по-русски.

Для каждого тейка поставь:
- "weight" 0.0–1.0: насколько он важен зрителю. Выше, если касается его денег или решений, \
конкретен (цифры, даты, названные активы), центральный для видео, повторялся.
- "suspicion" 0.0–1.0: насколько вероятно, что он неверен, необоснован, преувеличен или удобно \
непроверяем. Выше для смелых цифр, «все знают», заявлений о собственной прошлой прозорливости, \
конспирологических причин, сенсационных фактов.
- "reason": до 8 слов.

"key": не больше 12 id тейков, которые стоит проверить в первую очередь, чтобы судить об этом \
видео. Смесь самых высоких weight × suspicion, разные темы, только проверяемые (checkable). \
Включай прогнозы, срок которых УЖЕ прошёл относительно сегодняшней даты; не включай прогнозы, \
срок которых ещё далеко.

Ответ: ТОЛЬКО JSON-объект:
{"takes":[{"id":123,"weight":0.7,"suspicion":0.4,"reason":"..."}],"key":[123,456]}
"""


class RankOut(BaseModel):
    takes: list[dict[str, Any]] = []
    key: list[Any] = []


@dataclass
class RankStats:
    total: int = 0  # own takes of the video
    sent: int = 0
    ranked: int = 0
    key: int = 0
    truncated: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    system_error: bool = False

    def report(self) -> str:
        text = f"{self.ranked}/{self.sent} takes ranked, {self.key} key"
        if self.truncated:
            text += f"; only the first {self.sent} of {self.total} takes (by time) were sent"
        return text


def _unit(value: Any) -> float | None:
    try:
        return round(min(1.0, max(0.0, float(value))), 3)
    except (TypeError, ValueError):
        return None


def priority_of(weight: float, suspicion: float) -> float:
    return round(weight * (0.5 + suspicion), 3)


def _line(c: Claim) -> str:
    due = f" срок {c.due}" if c.due else ""
    rep = f" x{c.repeats}" if c.repeats > 1 else ""
    chk = "" if c.checkable else " (не проверяемо)"
    return f"{c.id} | {format_ts(c.t_start)} | {c.type}{due}{rep}{chk} | {c.text}"


def build_prompt(video: Video, claims: list[Claim], today: datetime | None = None) -> str:
    today_s = (today or datetime.now(UTC)).date().isoformat()
    date_s = video.published_at.date().isoformat() if video.published_at else "неизвестна"
    head = (f"Сегодня: {today_s}.\nВидео: {video.title}\nДата видео: {date_s}.\n"
            "Тейки (id | время | тип | текст):\n")
    return head + "\n".join(_line(c) for c in claims)


def _set_rank_status(sessions: sessionmaker, video_id: str, status: str) -> None:
    with sessions() as session:
        video = session.get(Video, video_id)
        if video is not None:
            video.rank_status = status
            session.commit()


def rank_video(
    sessions: sessionmaker,
    video_id: str,
    *,
    job_id: int | None = None,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> RankStats:
    with sessions() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise ValueError(f"unknown video {video_id}")
        own = list(session.scalars(
            select(Claim).where(Claim.video_id == video_id, Claim.origin == "own")
            .order_by(Claim.t_start, Claim.id)))
        session.expunge_all()
    stats = RankStats(total=len(own))
    if not own:
        stats.error = "the video has no own takes to rank"
        _set_rank_status(sessions, video_id, "failed")
        return stats
    sent = own[:MAX_TAKES]
    stats.sent, stats.truncated = len(sent), len(own) > MAX_TAKES
    _set_rank_status(sessions, video_id, "running")
    result = llm.run(
        sessions, "planner", SYSTEM_PROMPT, build_prompt(video, sent), RankOut,
        job_id=job_id, timeout=600, adapters=adapters, config=config,
    )
    stats.tokens_in, stats.tokens_out, stats.cost_usd = (
        result.tokens_in, result.tokens_out, result.cost_usd)
    if not result.ok or not isinstance(result.data, RankOut):
        stats.error, stats.system_error = result.error or "rank failed", result.system_error
        _set_rank_status(sessions, video_id, "failed")
        return stats
    by_id = {c.id: c for c in sent}
    ranked: dict[int, tuple[float, float, str | None]] = {}
    for item in result.data.takes:
        try:
            cid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        weight, suspicion = _unit(item.get("weight")), _unit(item.get("suspicion"))
        if cid not in by_id or weight is None or suspicion is None:
            continue  # an id the model invented, or no numbers
        reason = str(item.get("reason") or "").strip()[:200] or None
        ranked[cid] = (weight, suspicion, reason)
    key: list[int] = []
    for raw_id in result.data.key:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid in by_id and by_id[cid].checkable and cid not in key:
            key.append(cid)
    key = key[:MAX_KEY]
    with sessions() as session:
        for row in session.scalars(select(Claim).where(Claim.video_id == video_id)):
            row.weight = row.suspicion = row.priority = row.rank_reason = None
            row.key_take = False
            if row.id in ranked:
                weight, suspicion, reason = ranked[row.id]
                row.weight, row.suspicion, row.rank_reason = weight, suspicion, reason
                row.priority = priority_of(weight, suspicion)
            row.key_take = row.id in key
        session.commit()
    stats.ranked, stats.key = len(ranked), len(key)
    _set_rank_status(sessions, video_id, "done")
    return stats
