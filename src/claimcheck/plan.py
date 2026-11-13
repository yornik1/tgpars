"""Plan stage: one planner call per channel picks the videos worth processing first."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from . import llm
from .models import Channel, Video

MAX_PICKS = 5

SYSTEM_PROMPT = """\
Ты планируешь проверку блогера: нужно оценить, насколько ему можно верить, при минимальных \
затратах. Из списка видео выбери не больше 5, которые стоит обработать первыми, и расставь их по \
порядку (rank 1 = первым). Отвечай по-русски.

Правила выбора:
- Предпочитай видео возрастом 3–10 недель, в названии которых обещаны прогнозы, планы, сроки \
(«до 16-го числа», «планы на сентябрь», «когда продавать»): их предсказания уже можно \
сравнить с тем, что произошло.
- Включи не больше одного из самых свежих видео, чтобы увидеть, что он говорит сейчас.
- Избегай очень длинных эфиров, если подойдёт более короткий.
- Пропускай видео, у которых extracted = да.

Ответ: ТОЛЬКО JSON-объект:
{"videos":[{"id":"yt:...","rank":1,"reason":"до 12 слов"}]}
"""


class PlanOut(BaseModel):
    videos: list[dict[str, Any]] = []


@dataclass
class PlanStats:
    picks: list[tuple[str, int, str]] = field(default_factory=list)  # (video id, rank, reason)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    system_error: bool = False


def build_prompt(channel: Channel, videos: list[Video], today: datetime | None = None) -> str:
    today_s = (today or datetime.now(UTC)).date().isoformat()
    lines = [f"Сегодня: {today_s}.", f"Канал: {channel.title or channel.id}",
             "Видео (id | название | дата | длительность | extracted):"]
    for v in videos:
        date_s = v.published_at.date().isoformat() if v.published_at else "?"
        dur = f"{v.duration // 60} мин" if v.duration else "?"
        done = "да" if v.extract_status == "done" else "нет"
        lines.append(f"{v.id} | {v.title} | {date_s} | {dur} | {done}")
    return "\n".join(lines)


def plan_channel(
    sessions: sessionmaker,
    channel_id: str,
    *,
    job_id: int | None = None,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> PlanStats:
    with sessions() as session:
        channel = session.get(Channel, channel_id)
        if channel is None:
            raise ValueError(f"unknown channel {channel_id}")
        videos = list(session.scalars(
            select(Video).where(Video.channel_id == channel_id).order_by(Video.position)))
        session.expunge_all()
    stats = PlanStats()
    if not videos:
        stats.error = "the channel has no videos: run list first"
        return stats
    result = llm.run(
        sessions, "planner", SYSTEM_PROMPT, build_prompt(channel, videos), PlanOut,
        job_id=job_id, timeout=600, adapters=adapters, config=config,
    )
    stats.tokens_in, stats.tokens_out, stats.cost_usd = (
        result.tokens_in, result.tokens_out, result.cost_usd)
    if not result.ok or not isinstance(result.data, PlanOut):
        stats.error, stats.system_error = result.error or "plan failed", result.system_error
        return stats
    todo = {v.id: v for v in videos if v.extract_status != "done"}
    picks: dict[str, tuple[int, str]] = {}
    for item in result.data.videos:
        vid = str(item.get("id") or "")
        if vid not in todo or vid in picks:
            continue  # invented, or already extracted
        try:
            rank = int(item.get("rank"))
        except (TypeError, ValueError):
            rank = len(picks) + 1
        picks[vid] = (rank, str(item.get("reason") or "").strip()[:300])
    ordered = sorted(picks.items(), key=lambda kv: kv[1][0])[:MAX_PICKS]
    with sessions() as session:
        for row in session.scalars(select(Video).where(Video.channel_id == channel_id)):
            row.plan_rank = row.plan_reason = None
        for position, (vid, (_, reason)) in enumerate(ordered, 1):
            row = session.get(Video, vid)
            row.plan_rank, row.plan_reason = position, reason or None
            stats.picks.append((vid, position, reason))
        session.commit()
    return stats
