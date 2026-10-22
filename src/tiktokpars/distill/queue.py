"""The pipeline queue: one ``pipeline_items`` row per (video, stage).

Statuses: queued -> running -> done | error | skipped; ``removed`` is set by the
person (🗑) and is never claimed nor overwritten by :func:`enqueue` -- only an
explicit :func:`restore` brings such a row back.

Every function opens its own short session. The engine runs each transaction
as ``BEGIN IMMEDIATE`` (see ``db/session.py``), so a read-then-write here holds
the write lock from its first statement and two processes cannot interleave.

Datetimes are UTC and always written through the ``DateTime`` column type, so
SQLite's string comparison of ``next_attempt_at`` against ``now`` is valid.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from ..db.models import PipelineItem

STAGES = ("transcribe", "triage", "distill", "dig", "poc")
STATUSES = ("queued", "running", "done", "error", "removed", "skipped")
# ⭐/🧪 put an item ahead of the regular flow (backlog uses negative priorities).
BYPASS_PRIORITY = 100
BACKOFF = timedelta(minutes=10)

Sessions = Callable[[], Session]

_NO_SYNC = {"synchronize_session": False}


def _utc(value: datetime | None = None) -> datetime:
    """Aware UTC datetime; a naive value is taken as UTC already."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _check_stage(stage: str) -> None:
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")


def _set_status(sessions: Sessions, item_id: int, from_status: str, **values) -> bool:
    """Move one row from ``from_status``; False if it is no longer in that status."""
    values.setdefault("updated_at", _utc())
    with sessions() as session:
        result = session.execute(
            update(PipelineItem)
            .where(PipelineItem.id == item_id, PipelineItem.status == from_status)
            .values(**values)
            .execution_options(**_NO_SYNC)
        )
        session.commit()
        return result.rowcount > 0


def enqueue(
    sessions: Sessions,
    video_id: str,
    stage: str,
    *,
    priority: int = 0,
    bypass_limit: bool = False,
    reset: bool = False,
) -> bool:
    """Queue a video for a stage (upsert on ``(video_id, stage)``).

    A ``removed`` row is never touched. A finished row (done / error / skipped)
    is queued again only with ``reset=True``. ``bypass_limit`` (⭐/🧪) also
    clears the daily-limit wait and lifts the priority. Returns True when a row
    was created or changed.
    """
    with sessions() as session:
        changed = enqueue_in(
            session, video_id, stage, priority=priority, bypass_limit=bypass_limit, reset=reset
        )
        if changed:
            session.commit()
        return changed


def enqueue_in(
    session: Session,
    video_id: str,
    stage: str,
    *,
    priority: int = 0,
    bypass_limit: bool = False,
    reset: bool = False,
) -> bool:
    """:func:`enqueue` inside the caller's transaction (no commit), so a stage can
    finish its item and queue the next stage atomically."""
    _check_stage(stage)
    now = _utc()
    if bypass_limit:
        priority = max(priority, BYPASS_PRIORITY)
    item = session.scalar(
        select(PipelineItem).where(PipelineItem.video_id == video_id, PipelineItem.stage == stage)
    )
    if item is None:
        session.add(PipelineItem(
            video_id=video_id, stage=stage, status="queued", priority=priority,
            bypass_limit=bypass_limit, created_at=now, updated_at=now,
        ))
        session.flush()
        return True
    if item.status == "removed":
        return False

    changed = False
    if reset and item.status in ("done", "error", "skipped"):
        item.status = "queued"
        item.attempts = 0
        item.next_attempt_at = None
        item.error = None
        changed = True
    if item.status in ("queued", "running"):
        if bypass_limit and not item.bypass_limit:
            item.bypass_limit = True
            changed = True
        if bypass_limit and item.next_attempt_at is not None and item.status == "queued":
            item.next_attempt_at = None
            item.error = None
            changed = True
        if priority > item.priority:
            item.priority = priority
            changed = True
    if changed:
        item.updated_at = now
    return changed


def claim(
    engine_or_sessions: Engine | Sessions, stage: str, now: datetime | None = None
) -> PipelineItem | None:
    """Atomically take the next due ``queued`` item of a stage, or None.

    A single ``UPDATE ... WHERE id=(SELECT ...) RETURNING`` is the first
    statement of its own transaction, so two workers never get the same row.
    """
    _check_stage(stage)
    now = _utc(now)
    pick = (
        select(PipelineItem.id)
        .where(
            PipelineItem.stage == stage,
            PipelineItem.status == "queued",
            (PipelineItem.next_attempt_at.is_(None)) | (PipelineItem.next_attempt_at <= now),
        )
        .order_by(PipelineItem.priority.desc(), PipelineItem.id)
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        update(PipelineItem)
        .where(PipelineItem.id == pick)
        .values(status="running", attempts=PipelineItem.attempts + 1, updated_at=now)
        .returning(PipelineItem)
        .execution_options(**_NO_SYNC)
    )
    if isinstance(engine_or_sessions, Engine):
        session = Session(engine_or_sessions, expire_on_commit=False)
    else:
        session = engine_or_sessions()
    with session:
        item = session.scalars(stmt).one_or_none()
        session.commit()
        return item


def finish(sessions: Sessions, item_id: int, status: str = "done", error: str | None = None) -> bool:
    """Close a running item. False if it was removed (or reset) meanwhile:
    then the caller must not store the result nor queue the next stage."""
    if status not in ("done", "error", "skipped"):
        raise ValueError(f"finish() status must be done/error/skipped, not {status!r}")
    return _set_status(sessions, item_id, "running", status=status, error=error)


def fail(
    sessions: Sessions,
    item_id: int,
    error: str,
    *,
    system: bool = False,
    max_attempts: int = 3,
) -> bool:
    """Record a failed run of a running item.

    ``system`` (not logged in, network, rate limit): back to the queue without
    burning the attempt. Otherwise retry after ``10 min × attempts`` until
    ``max_attempts``, then ``error``. False if the item is no longer running.
    """
    now = _utc()
    with sessions() as session:
        attempts = session.scalar(
            select(PipelineItem.attempts).where(
                PipelineItem.id == item_id, PipelineItem.status == "running"
            )
        )
        if attempts is None:
            return False
        if system:
            values = {"status": "queued", "attempts": max(attempts - 1, 0),
                      "next_attempt_at": None}
        elif attempts < max_attempts:
            values = {"status": "queued", "next_attempt_at": now + BACKOFF * attempts}
        else:
            values = {"status": "error"}
        session.execute(
            update(PipelineItem)
            .where(PipelineItem.id == item_id, PipelineItem.status == "running")
            .values(error=error, updated_at=now, **values)
            .execution_options(**_NO_SYNC)
        )
        session.commit()
        return True


def defer(sessions: Sessions, item_id: int, until: datetime, reason: str) -> bool:
    """Put a running item back until ``until`` (daily limit); the attempt is not burned."""
    return _set_status(
        sessions, item_id, "running", status="queued", next_attempt_at=_utc(until),
        error=reason, attempts=func.max(PipelineItem.attempts - 1, 0),
    )


def remove_video(sessions: Sessions, video_id: str) -> int:
    """🗑: every stage of the video -> ``removed``, remembering the old status."""
    with sessions() as session:
        result = session.execute(
            update(PipelineItem)
            .where(PipelineItem.video_id == video_id, PipelineItem.status != "removed")
            .values(prev_status=PipelineItem.status, status="removed", updated_at=_utc())
            .execution_options(**_NO_SYNC)
        )
        session.commit()
        return result.rowcount


def restore(sessions: Sessions, item_id: int) -> bool:
    """«Вернуть»: undo the removal of the item's whole video.

    Finished stages (done / skipped) come back as they were -- no tokens are
    spent twice; unfinished ones are queued again with a fresh attempt count.
    The 🗑 mark is dropped so the card shows in the feed again.
    """
    from ..db.models import Feedback, Video  # local: keeps the queue module's imports minimal

    with sessions() as session:
        item = session.get(PipelineItem, item_id)
        if item is None or item.status != "removed":
            return False
        if session.get(Video, item.video_id) is None:
            return False  # forgotten entirely (files and rows deleted): nothing to resume
        now = _utc()
        for row in session.scalars(select(PipelineItem).where(
                PipelineItem.video_id == item.video_id, PipelineItem.status == "removed")):
            if row.prev_status in ("done", "skipped"):
                row.status = row.prev_status
            else:
                row.status, row.attempts, row.next_attempt_at, row.error = "queued", 0, None, None
            row.prev_status = None
            row.updated_at = now
        session.execute(
            delete(Feedback).where(Feedback.video_id == item.video_id, Feedback.kind == "trash"))
        session.commit()
        return True


def retry(sessions: Sessions, item_id: int) -> bool:
    """«Повторить»: error -> queued with a fresh attempt count."""
    return _set_status(sessions, item_id, "error", status="queued", attempts=0,
                       next_attempt_at=None, error=None)


def recover_running(sessions: Sessions) -> int:
    """At daemon start (under its lock): items left ``running`` by a killed run -> queued."""
    with sessions() as session:
        result = session.execute(
            update(PipelineItem)
            .where(PipelineItem.status == "running")
            .values(status="queued", updated_at=_utc())
            .execution_options(**_NO_SYNC)
        )
        session.commit()
        return result.rowcount


def counts(sessions: Sessions) -> dict[str, dict[str, int]]:
    """``{stage: {status: n}}`` for every stage (empty dict when nothing is there)."""
    out: dict[str, dict[str, int]] = {stage: {} for stage in STAGES}
    with sessions() as session:
        rows = session.execute(
            select(PipelineItem.stage, PipelineItem.status, func.count())
            .group_by(PipelineItem.stage, PipelineItem.status)
        )
        for stage, status, n in rows:
            out.setdefault(stage, {})[status] = n
    return out


def list_items(
    sessions: Sessions,
    stage: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[PipelineItem]:
    """Queue rows for the «Очереди» tab, most recently changed first."""
    query = select(PipelineItem)
    if stage:
        query = query.where(PipelineItem.stage == stage)
    if status:
        query = query.where(PipelineItem.status == status)
    query = query.order_by(PipelineItem.updated_at.desc(), PipelineItem.id.desc()).limit(limit)
    with sessions() as session:
        return list(session.scalars(query))
