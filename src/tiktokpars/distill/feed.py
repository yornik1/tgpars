"""The feed is an inbox. Each useful card sits in «Входящие» until the person
decides: ✓ done -> «Архив», 📌 todo -> «Сделать», 👎 -> «Отсеяно».

Inbox sections: «Готовы проверки» (🔎/🧪 asked for and finished), «Новые
карточки» (made in the last 48 h, one per cluster) and «Лучшее из того, что
есть» (the best older unhandled cards when there are few new ones).

"New" is about when the CARD was made (``Analysis.created_at``), not when the video
was posted: a card about a year-old video found by «🔥 Потратить остаток» is news too.

| button | queue transition                                        | profile        |
|--------|---------------------------------------------------------|----------------|
| up     | if the video has no distill card yet -> distill queued  | +1 category    |
| down   | card leaves the feed; its tokens count as wasted        | -1 category    |
| star   | dig queued (no card yet -> distill first, then dig)     | +1 category    |
| poc    | poc queued (no dig yet -> dig first, then poc)          | --             |
| trash  | every stage of the video -> removed                     | --             |
| done   | card leaves the inbox (and «Сделать») for «Архив»       | --             |
| todo   | card leaves the inbox for «Сделать»                     | --             |

star/poc bypass the daily limits. "Then dig/poc" is done by the pipeline: after
distill/dig it checks for a star/poc feedback row on the video.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from ..db.models import Analysis, Feedback, PipelineItem, ProfileStat, Video, as_utc, iso_utc
from . import queue
from .prompts import CATEGORY_LABELS

NEW_WINDOW = timedelta(hours=48)
FILL_BELOW = 3  # fewer new findings than this -> show «Лучшее из того, что есть»
WEAK_BELOW = 5  # the best card scores less -> «пока слабое — добавьте каналы»
KINDS = ("up", "down", "star", "poc", "trash", "done", "todo")
# done and todo exclude each other: the latest one wins.
EXCLUSIVE = {"up": "down", "down": "up", "done": "todo", "todo": "done"}


def _video_date(v: Video) -> datetime | None:
    return as_utc(v.posted_at) or as_utc(v.first_seen_at)


def _hidden_ids(session: Session) -> set[str]:
    """Videos the person dismissed: 👎, 🗑 or removed from the queues."""
    down = session.scalars(select(Feedback.video_id).where(Feedback.kind.in_(("down", "trash")))).all()
    removed = session.scalars(select(PipelineItem.video_id).where(PipelineItem.status == "removed")).all()
    return set(down) | set(removed)


def _handled_ids(session: Session) -> set[str]:
    """Videos the person already decided on: ✓ done or 📌 todo."""
    return set(session.scalars(select(Feedback.video_id).where(Feedback.kind.in_(("done", "todo")))))


def _clusters_of(session: Session, ids: set[str]) -> set[int]:
    if not ids:
        return set()
    return set(session.scalars(select(Analysis.cluster_id).where(
        Analysis.kind == "distill", Analysis.cluster_id.is_not(None), Analysis.video_id.in_(ids))))


def _cards_for(session: Session, ids: list[str]) -> list[dict[str, Any]]:
    """card_json of each id's distill card, in the order of ``ids``."""
    out = []
    for vid in ids:
        row = session.execute(
            select(Analysis, Video).join(Video, Video.video_id == Analysis.video_id)
            .where(Analysis.video_id == vid, Analysis.kind == "distill")
        ).first()
        if row is not None:
            out.append(card_json(session, row[1], row[0]))
    return out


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
    exclude: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Unhandled cards MADE since ``since`` (default: the last 48 h) scored at least
    ``min_score``, one per cluster, at most ``limit``, best first."""
    since = since or (now or datetime.now(UTC)) - NEW_WINDOW
    conditions = [Analysis.created_at >= since, func.coalesce(Analysis.score, 0) >= min_score]
    if category:
        conditions.append(Analysis.category == category)
    # ✓/📌 on a card takes its near-duplicates out of the inbox too.
    handled = _handled_ids(session)
    return _best_per_cluster(session, *conditions, limit=limit,
                             exclude=handled | set(exclude or ()),
                             exclude_clusters=_clusters_of(session, handled))


def results_ready(session: Session, *, category: str | None = None) -> list[dict[str, Any]]:
    """Unhandled cards whose asked-for 🔎 check or 🧪 prototype is finished,
    the latest result first: they head the inbox until the person decides."""
    asked = session.execute(select(Feedback.video_id, Feedback.kind)
                            .where(Feedback.kind.in_(("star", "poc")))).all()
    want = {(vid, "dig" if kind == "star" else "poc") for vid, kind in asked}
    if not want:
        return []
    skip = _hidden_ids(session) | _handled_ids(session)
    results = session.execute(
        select(Analysis.video_id, Analysis.kind, Analysis.created_at)
        .where(Analysis.kind.in_(("dig", "poc")), Analysis.video_id.in_({v for v, _ in want}))
    ).all()
    latest: dict[str, datetime] = {}
    for vid, kind, made in results:
        if (vid, kind) in want and vid not in skip:
            made = as_utc(made) or datetime.min.replace(tzinfo=UTC)
            latest[vid] = max(latest.get(vid, made), made)
    cards = _cards_for(session, sorted(latest, key=latest.get, reverse=True))
    return [c for c in cards if not category or c["category"] == category]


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
    handled = _handled_ids(session)
    return _best_per_cluster(session, *conditions, limit=limit, exclude=ids | handled,
                             exclude_clusters=clusters | _clusters_of(session, handled))


def main_feed(
    session: Session,
    *,
    limit: int = 10,
    min_score: float = 0,
    category: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """What «Входящие» shows: finished checks first, then new cards, and when there
    are fewer than three of those, the best of what exists so the screen is never
    empty. Cards the person marked ✓ or 📌 are not here."""
    ready = results_ready(session, category=category)
    ready_ids = {c["video_id"] for c in ready}
    new = new_findings(session, limit=limit, min_score=min_score, category=category, now=now,
                       exclude=ready_ids)
    best: list[dict[str, Any]] = []
    if len(new) < FILL_BELOW:
        best = best_existing(session, limit=max(FILL_BELOW, limit - len(new)),
                             exclude=[*new, *ready_ids], category=category)
    # «Пока слабое»: the best of what exists is still below a useful score.
    top = max((c["score"] or 0 for c in best), default=None)
    return {"ready": ready, "new": new, "best": best, "weak": top is not None and top < WEAK_BELOW,
            "counts": counts(session)}


def counts(session: Session) -> dict[str, int]:
    """How many cards wait in «Сделать» and lie in «Архив» (for the tab labels)."""
    hidden = _hidden_ids(session)
    rows = session.execute(select(Feedback.video_id, Feedback.kind)
                           .where(Feedback.kind.in_(("done", "todo")))).all()
    done = {v for v, k in rows if k == "done"}
    todo = {v for v, k in rows if k == "todo"} - done - hidden
    return {"todo": len(todo), "done": len(done)}


def todo_list(session: Session, *, category: str | None = None) -> list[dict[str, Any]]:
    """«Сделать»: cards marked 📌 and not yet ✓ or 👎, the latest 📌 first."""
    skip = _hidden_ids(session) | set(session.scalars(
        select(Feedback.video_id).where(Feedback.kind == "done")))
    ids = [v for v in session.scalars(select(Feedback.video_id).where(Feedback.kind == "todo")
                                      .order_by(Feedback.ts.desc())) if v not in skip]
    cards = _cards_for(session, list(dict.fromkeys(ids)))
    return [c for c in cards if not category or c["category"] == category]


def archive(
    session: Session,
    *,
    category: str | None = None,
    q: str | None = None,
    rejected: bool = False,
    done: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """All cards, newest video first (search goes here). ``rejected``: what the
    models filtered out plus cards marked 👎; ``done``: «Архив», the cards marked ✓,
    the latest ✓ first."""
    query = select(Analysis, Video).join(Video, Video.video_id == Analysis.video_id)
    downs = select(Feedback.video_id).where(Feedback.kind == "down")
    if rejected:
        # Filtered out at triage or distill and never got a useful card later, or 👎.
        useful_ids = select(Analysis.video_id).where(Analysis.kind == "distill", Analysis.useful.is_(True))
        query = query.where(or_(
            and_(Analysis.kind.in_(("triage", "distill")), Analysis.useful.is_(False),
                 Analysis.video_id.not_in(useful_ids)),
            and_(Analysis.kind == "distill", Analysis.video_id.in_(downs)),
        ))
    else:
        query = query.where(Analysis.kind == "distill", Analysis.useful.is_(True))
    if done:
        query = query.join(Feedback, (Feedback.video_id == Analysis.video_id)
                           & (Feedback.kind == "done")).where(Analysis.video_id.not_in(downs))
    if category:
        query = query.where(Analysis.category == category)
    if q:
        like = f"%{q}%"
        query = query.where(or_(
            Analysis.headline.ilike(like), Analysis.json.ilike(like),
            Video.title.ilike(like), Video.description.ilike(like),
        ))
    newest = func.coalesce(Video.posted_at, Video.first_seen_at).desc()
    query = query.order_by(Feedback.ts.desc(), newest) if done else query.order_by(newest)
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
        if kind in EXCLUSIVE:
            # Latest wins: 👍 then 👎 is a 👎; 📌 then ✓ is ✓.
            other = EXCLUSIVE[kind]
            prev = session.scalars(
                select(Feedback).where(Feedback.video_id == video_id, Feedback.kind == other)
            ).first()
            if prev is not None:
                session.delete(prev)
                if other in ("up", "down"):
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
