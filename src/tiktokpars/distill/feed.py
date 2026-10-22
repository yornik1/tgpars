"""The feed: «Новые находки» (cards made in the last 48 h, one per cluster),
«Лучшее из того, что есть» (the best older cards when there are few new ones) and
the archive, plus what each feedback button does to the queues and the profile.

"New" is about when the CARD was made (``Analysis.created_at``), not when the video
was posted: a card about a year-old video found by «🔥 Потратить остаток» is news too.

| button | queue transition                                        | profile        |
|--------|---------------------------------------------------------|----------------|
| up     | if the video has no distill card yet -> distill queued  | +1 category    |
| down   | card leaves the feed; its tokens count as wasted        | -1 category    |
| star   | dig queued (no card yet -> distill first, then dig)     | +1 category    |
| poc    | poc queued (no dig yet -> dig first, then poc)          | --             |
| trash  | every stage of the video -> removed                     | --             |

star/poc bypass the daily limits. "Then dig/poc" is done by the pipeline: after
distill/dig it checks for a star/poc feedback row on the video.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from ..db.models import Analysis, Feedback, PipelineItem, ProfileStat, Video, as_utc, iso_utc
from . import queue
from .prompts import CATEGORY_LABELS

NEW_WINDOW = timedelta(hours=48)
FILL_BELOW = 3  # fewer new findings than this -> show «Лучшее из того, что есть»
WEAK_BELOW = 5  # the best card scores less -> «пока слабое — добавьте каналы»
KINDS = ("up", "down", "star", "poc", "trash")


def _video_date(v: Video) -> datetime | None:
    return as_utc(v.posted_at) or as_utc(v.first_seen_at)


def _hidden_ids(session: Session) -> set[str]:
    """Videos the person dismissed: 👎, 🗑 or removed from the queues."""
    down = session.scalars(select(Feedback.video_id).where(Feedback.kind.in_(("down", "trash")))).all()
    removed = session.scalars(select(PipelineItem.video_id).where(PipelineItem.status == "removed")).all()
    return set(down) | set(removed)


def _loads(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def card_json(
    session: Session, video: Video, card: Analysis, *, similar: int = 0
) -> dict[str, Any]:
    """Everything the page needs to draw one card."""
    vid = video.video_id
    extra = {
        a.kind: a for a in session.scalars(
            select(Analysis).where(Analysis.video_id == vid, Analysis.kind.in_(("dig", "poc")))
        )
    }
    stages = {
        i.stage: {"status": i.status, "error": i.error, "id": i.id}
        for i in session.scalars(select(PipelineItem).where(PipelineItem.video_id == vid))
    }
    feedback = sorted(set(session.scalars(select(Feedback.kind).where(Feedback.video_id == vid))))
    date = _video_date(video)
    return {
        "video_id": vid,
        "platform": video.platform,
        "username": video.username,
        "url": video.url,
        "title": video.title or (video.description or "")[:120],
        "duration": video.duration,
        "date": date.isoformat() if date else None,
        # /files/thumb serves the local copy or redirects to the platform's cover.
        "thumb": f"/files/thumb/{vid}" if (video.thumb_path or video.thumbnail_url) else None,
        "category": card.category,
        "category_label": CATEGORY_LABELS.get(card.category or "", card.category or ""),
        "useful": card.useful,
        "score": card.score,
        "headline": card.headline,
        "created_at": iso_utc(card.created_at),
        "card": _loads(card.json),
        "dig": _loads(extra["dig"].json) if "dig" in extra else None,
        "poc": _loads(extra["poc"].json) if "poc" in extra else None,
        "stages": stages,
        "feedback": feedback,
        "similar": similar,
        "cluster_id": card.cluster_id,
    }


def _best_per_cluster(
    session: Session, *conditions: Any, limit: int, exclude: set[str] | None = None,
    exclude_clusters: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Useful distill cards matching ``conditions``, the best of each cluster,
    highest score first, at most ``limit``. Dismissed videos never show."""
    hidden = _hidden_ids(session) | set(exclude or ())
    # 👎/🗑 on a card dismisses its whole cluster: a near-duplicate must not take its place.
    dismissed = select(Feedback.video_id).where(Feedback.kind.in_(("down", "trash")))
    skip_clusters = set(exclude_clusters or ()) | set(session.scalars(
        select(Analysis.cluster_id).where(
            Analysis.kind == "distill", Analysis.cluster_id.is_not(None),
            Analysis.video_id.in_(dismissed))))
    rows = session.execute(
        select(Analysis, Video)
        .join(Video, Video.video_id == Analysis.video_id)
        .where(Analysis.kind == "distill", Analysis.useful.is_(True), *conditions)
    ).all()
    best: dict[Any, tuple[Analysis, Video]] = {}
    sizes: dict[Any, int] = {}
    for card, video in rows:
        if video.video_id in hidden or card.cluster_id in skip_clusters:
            continue
        key = card.cluster_id if card.cluster_id is not None else f"v:{video.video_id}"
        sizes[key] = sizes.get(key, 0) + 1
        cur = best.get(key)
        if cur is None or (card.score or 0) > (cur[0].score or 0):
            best[key] = (card, video)
    ranked = sorted(best.items(), key=lambda kv: (kv[1][0].score or 0), reverse=True)[:limit]
    return [card_json(session, v, c, similar=sizes[k] - 1) for k, (c, v) in ranked]


def new_findings(
    session: Session,
    *,
    limit: int = 10,
    min_score: float = 0,
    since: datetime | None = None,
    category: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Cards MADE since ``since`` (default: the last 48 h) scored at least
    ``min_score``, one per cluster, at most ``limit``, best first."""
    since = since or (now or datetime.now(UTC)) - NEW_WINDOW
    conditions = [Analysis.created_at >= since, func.coalesce(Analysis.score, 0) >= min_score]
    if category:
        conditions.append(Analysis.category == category)
    return _best_per_cluster(session, *conditions, limit=limit)


def best_existing(
    session: Session,
    *,
    limit: int = 10,
    exclude: list[dict[str, Any]] | set[str] | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """The best useful cards of all time (no score floor), one per cluster.
    ``exclude`` = cards already shown (dicts from :func:`new_findings` or ids):
    neither they nor their clusters come back."""
    ids: set[str] = set()
    clusters: set[int] = set()
    for item in exclude or ():
        if isinstance(item, dict):
            ids.add(item["video_id"])
            if item.get("cluster_id") is not None:
                clusters.add(item["cluster_id"])
        else:
            ids.add(item)
    conditions = [Analysis.category == category] if category else []
    return _best_per_cluster(session, *conditions, limit=limit, exclude=ids,
                             exclude_clusters=clusters)


def main_feed(
    session: Session,
    *,
    limit: int = 10,
    min_score: float = 0,
    category: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """What the «Лента» screen shows: new findings, and when there are fewer than
    three of them, the best of what exists so the screen is never empty."""
    new = new_findings(session, limit=limit, min_score=min_score, category=category, now=now)
    best: list[dict[str, Any]] = []
    if len(new) < FILL_BELOW:
        best = best_existing(session, limit=max(FILL_BELOW, limit - len(new)), exclude=new,
                             category=category)
    # «Пока слабое»: the best of what exists is still below a useful score.
    top = max((c["score"] or 0 for c in best), default=None)
    return {"new": new, "best": best, "weak": top is not None and top < WEAK_BELOW}


def archive(
    session: Session,
    *,
    category: str | None = None,
    q: str | None = None,
    rejected: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """All cards, newest video first. ``rejected`` shows what the models filtered out."""
    query = select(Analysis, Video).join(Video, Video.video_id == Analysis.video_id)
    if rejected:
        # Filtered out at triage or distill, and never got a useful card later.
        useful_ids = select(Analysis.video_id).where(Analysis.kind == "distill", Analysis.useful.is_(True))
        query = query.where(
            Analysis.kind.in_(("triage", "distill")),
            Analysis.useful.is_(False),
            Analysis.video_id.not_in(useful_ids),
        )
    else:
        query = query.where(Analysis.kind == "distill", Analysis.useful.is_(True))
    if category:
        query = query.where(Analysis.category == category)
    if q:
        like = f"%{q}%"
        query = query.where(or_(
            Analysis.headline.ilike(like), Analysis.json.ilike(like),
            Video.title.ilike(like), Video.description.ilike(like),
        ))
    query = query.order_by(func.coalesce(Video.posted_at, Video.first_seen_at).desc())
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for card, video in session.execute(query.offset(offset).limit(limit * 2)):
        if video.video_id in seen:  # triage + distill rows of the same video
            continue
        seen.add(video.video_id)
        out.append(card_json(session, video, card))
        if len(out) >= limit:
            break
    return out


def _bump(session: Session, category: str | None, field: str, delta: int = 1) -> None:
    if not category:
        return
    stat = session.get(ProfileStat, category)
    if stat is None:
        stat = ProfileStat(category=category, likes=0, dislikes=0)
        session.add(stat)
    setattr(stat, field, (getattr(stat, field) or 0) + delta)


def apply_feedback(sessions: Any, video_id: str, kind: str) -> dict[str, Any]:
    """Record a button press and apply its queue transition. Returns what changed."""
    if kind not in KINDS:
        raise ValueError(f"unknown feedback {kind!r}")
    changed: dict[str, Any] = {"kind": kind, "enqueued": []}
    with sessions() as session:
        if session.get(Video, video_id) is None:
            raise LookupError(f"video {video_id} is not in the database")
        cards = {
            a.kind: a for a in session.scalars(select(Analysis).where(Analysis.video_id == video_id))
        }
        distill = cards.get("distill")
        category = (distill or cards.get("triage") or Analysis()).category
        if kind in ("up", "down"):
            # Latest opinion wins: 👍 then 👎 is a 👎.
            other = "down" if kind == "up" else "up"
            prev = session.scalars(
                select(Feedback).where(Feedback.video_id == video_id, Feedback.kind == other)
            ).first()
            if prev is not None:
                session.delete(prev)
                _bump(session, category, "dislikes" if other == "down" else "likes", -1)
        already = session.scalars(
            select(Feedback).where(Feedback.video_id == video_id, Feedback.kind == kind)
        ).first()
        if already is None:
            session.add(Feedback(video_id=video_id, kind=kind))
            if kind in ("up", "star"):
                _bump(session, category, "likes")
            elif kind == "down":
                _bump(session, category, "dislikes")
        session.commit()
        # Any distill card counts, even one the model marked useless: ⭐ on «отсеяно»
        # means «dig it anyway», not «summarise it again».
        has_card = distill is not None
        has_dig = "dig" in cards

    def push(stage: str) -> None:
        # A failed/skipped row is retried; a finished one is not redone (⭐ twice
        # must not pay for a second dig).
        with sessions() as session:
            status = session.scalar(
                select(PipelineItem.status).where(
                    PipelineItem.video_id == video_id, PipelineItem.stage == stage
                )
            )
        reset = status in ("error", "skipped")
        if queue.enqueue(sessions, video_id, stage, bypass_limit=True, reset=reset):
            changed["enqueued"].append(stage)

    if kind == "up" and distill is None:
        push("distill")
    elif kind == "star" and not has_dig:
        push("dig" if has_card else "distill")
    elif kind == "poc":
        push("poc" if has_dig else ("dig" if has_card else "distill"))
    elif kind == "trash":
        changed["removed"] = queue.remove_video(sessions, video_id)
    return changed


def undo_feedback(sessions: Any, video_id: str, kind: str) -> bool:
    """Take back 👍/👎/⭐ (queues are left as they are)."""
    with sessions() as session:
        result = session.execute(
            delete(Feedback).where(Feedback.video_id == video_id, Feedback.kind == kind)
        )
        if result.rowcount:
            card = session.scalars(
                select(Analysis).where(Analysis.video_id == video_id, Analysis.kind.in_(("distill", "triage")))
            ).first()
            if kind in ("up", "star"):
                _bump(session, card.category if card else None, "likes", -1)
            elif kind == "down":
                _bump(session, card.category if card else None, "dislikes", -1)
        session.commit()
        return bool(result.rowcount)
