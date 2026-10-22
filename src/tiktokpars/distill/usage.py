"""Where the subscription tokens went: totals for the "Расход" tab.

Tokens = input + output + cache writes + cache reads, as reported by the CLI;
``cost_usd`` is the CLI's list-price equivalent (the subscription is flat, but
the number shows which stages and channels are expensive).

"Wasted" = calls spent on a video that turned out useless: the model said
``useful=false``, the person removed it from the queues, or pressed 👎.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Analysis, Feedback, LLMCall, PipelineItem, QuotaSnapshot, Video


def _tokens(c: LLMCall) -> int:
    return (c.input_tokens or 0) + (c.output_tokens or 0) + (c.cache_create or 0) + (c.cache_read or 0)


def _bucket() -> dict[str, float]:
    return {"calls": 0, "tokens": 0, "cost_usd": 0.0, "errors": 0}


def _add(b: dict[str, float], c: LLMCall) -> None:
    b["calls"] += 1
    b["tokens"] += _tokens(c)
    b["cost_usd"] += c.cost_usd or 0.0
    b["errors"] += 0 if c.ok else 1


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def wasted_video_ids(session: Session) -> set[str]:
    useless = session.scalars(
        select(Analysis.video_id).where(Analysis.kind.in_(("triage", "distill")), Analysis.useful.is_(False))
    ).all()
    # A video useless at triage but rescued by 👍 later gets a useful distill card.
    rescued = set(session.scalars(
        select(Analysis.video_id).where(Analysis.kind == "distill", Analysis.useful.is_(True))
    ).all())
    removed = session.scalars(select(PipelineItem.video_id).where(PipelineItem.status == "removed")).all()
    down = session.scalars(select(Feedback.video_id).where(Feedback.kind.in_(("down", "trash")))).all()
    return (set(useless) - rescued) | set(removed) | set(down)


def usage_report(session: Session, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    calls = session.scalars(select(LLMCall).where(LLMCall.ts >= since).order_by(LLMCall.ts)).all()

    vids = {c.video_id for c in calls if c.video_id}
    channel_of: dict[str, str] = {}
    if vids:
        for vid, platform, username in session.execute(
            select(Video.video_id, Video.platform, Video.username).where(Video.video_id.in_(vids))
        ):
            channel_of[vid] = f"{platform}:@{username}"
    wasted_ids = wasted_video_ids(session)

    total = _bucket()
    wasted = _bucket()
    by_stage: dict[str, dict[str, float]] = defaultdict(_bucket)
    by_model: dict[str, dict[str, float]] = defaultdict(_bucket)
    by_day: dict[str, dict[str, float]] = defaultdict(_bucket)
    by_channel: dict[str, dict[str, float]] = defaultdict(_bucket)
    for c in calls:
        _add(total, c)
        _add(by_stage[c.stage], c)
        _add(by_model[c.model], c)
        ts = c.ts if c.ts.tzinfo else c.ts.replace(tzinfo=UTC)
        _add(by_day[ts.astimezone().strftime("%Y-%m-%d")], c)
        if c.video_id:
            _add(by_channel[channel_of.get(c.video_id, "?")], c)
            if c.video_id in wasted_ids:
                _add(wasted, c)

    # Channel efficiency: useful cards per 100k tokens spent on the channel.
    useful_cards: dict[str, int] = defaultdict(int)
    if vids:
        for vid in session.scalars(
            select(Analysis.video_id).where(
                Analysis.kind == "distill", Analysis.useful.is_(True), Analysis.video_id.in_(vids)
            )
        ):
            useful_cards[channel_of.get(vid, "?")] += 1
    channels = []
    for name, b in by_channel.items():
        cards = useful_cards.get(name, 0)
        channels.append({
            "channel": name, **b, "useful_cards": cards,
            "cards_per_100k": round(cards / b["tokens"] * 100_000, 2) if b["tokens"] else 0.0,
        })
    channels.sort(key=lambda r: (r["cards_per_100k"], -r["tokens"]))

    snap = session.scalars(select(QuotaSnapshot).order_by(QuotaSnapshot.ts.desc()).limit(1)).first()
    quota = None
    if snap is not None:
        quota = {
            "ts": _iso(snap.ts), "five_hour": snap.five_hour, "seven_day": snap.seven_day,
            "five_hour_resets_at": _iso(snap.five_hour_resets_at),
            "seven_day_resets_at": _iso(snap.seven_day_resets_at),
        }

    def rows(d: dict[str, dict[str, float]], key: str) -> list[dict[str, Any]]:
        return sorted(({key: k, **v} for k, v in d.items()), key=lambda r: -r["tokens"])

    return {
        "days": days,
        "total": total,
        "wasted": wasted,
        "wasted_share": round(wasted["tokens"] / total["tokens"], 3) if total["tokens"] else 0.0,
        "by_stage": rows(by_stage, "stage"),
        "by_model": rows(by_model, "model"),
        "by_day": sorted(({"day": k, **v} for k, v in by_day.items()), key=lambda r: r["day"]),
        "by_channel": channels,
        "quota": quota,
    }
