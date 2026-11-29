"""«🔥 Потратить остаток»: spend the current 5-hour subscription window on purpose.

While burn mode is on (until the window resets or reaches ``burn_cap``):
  * daily limits are ignored;
  * when the queues run dry, work is added from the steps the person ticked
    (all three by default):
      ``dig``    Opus dig for every useful card scored at least ``burn_dig_min_score``
                 that has no dig yet (best score first);
      ``older``  already listed, never processed videos of the watched channels;
      ``deeper`` a deeper listing of each channel (once per burn) and the videos
                 it found;
  * prototypes are never queued by burn: only the 🧪 button builds one.

The daemon calls :func:`tick` every minute; the state lives in pipeline_settings,
so the web button and the daemon share it without a restart.

Night auto-burn (:func:`auto_start`): between ``auto_burn_from_hour`` and
``auto_burn_to_hour`` local time, when burn is off and the 5-hour window is closed
or not yet full, the daemon starts burn by itself. Its first ``claude`` call opens
a fresh window, so tokens that would expire unused overnight go to digs and old
videos. An auto burn ends at the end of the night at the latest, so the day keeps
what is left of the window. A manual stop at night keeps it off until morning.
:func:`tick` does the auto start itself, so the daemon only calls ``expire`` and ``tick``.

Why and when the last burn stopped is kept (``burn_stop_reason`` / ``burn_stopped_at``)
for the web page and for the «manual stop at night» rule.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select

from .. import service
from ..db.models import (
    Analysis,
    Feedback,
    PipelineItem,
    QuotaSnapshot,
    Video,
    WatchedChannel,
    as_utc,
    open_video,
)
from ..targets import Channel
from . import queue
from . import settings as cfg

log = logging.getLogger("tiktokpars.distill.burn")
_thread = threading.Thread  # tests swap this one name, never threading.Thread itself

UNTIL = "burn_until"
STARTED = "burn_started_at"
LISTED = "burn_listed"  # burn session id whose deeper channel listing was done
STEPS = "burn_steps"  # comma-separated subset of ALL_STEPS chosen at start
ALL_STEPS = ("dig", "older", "deeper")
DOING = "burn_doing"  # what a dry burn is doing now, shown on the page
DEPTH = "burn_depth"  # how deep the last deeper listing went (grows each dry burn)
SCOUTED = "burn_scouted"  # burn id whose scout run was started
DEPTHS = (60, 200, 500)  # videos per channel: each dry burn goes one step deeper
WINDOW = timedelta(hours=5)
REFILL_WHEN_BELOW = 2  # keep at least this many items waiting in a lane
REFILL_BATCH = 4
DEEP_LISTING = 60  # videos per channel for the once-per-burn deeper listing
BURN_PRIORITY = 20
STOP_REASON = "burn_stop_reason"  # cap | limit | window | night | manual
STOPPED_AT = "burn_stopped_at"
ENDS_BY = "burn_ends_by"  # what will end the running burn: "window" or "night"
AUTO_MIN_LEFT = timedelta(minutes=30)  # do not auto-start this close to the night's end

EventFn = Callable[..., None]


def latest_quota(sessions: Any) -> QuotaSnapshot | None:
    with sessions() as session:
        return session.scalars(
            select(QuotaSnapshot).order_by(QuotaSnapshot.ts.desc()).limit(1)
        ).first()


def until(sessions: Any) -> datetime | None:
    return cfg.get_time(sessions, UNTIL)


def _done_since(sessions: Any, since: datetime | None) -> dict[str, int]:
    """Stages finished since ``since``: {stage: n} (empty without a start time)."""
    if since is None:
        return {}
    with sessions() as session:
        return dict(session.execute(
            select(PipelineItem.stage, func.count())
            .where(PipelineItem.status == "done", PipelineItem.updated_at >= since)
            .group_by(PipelineItem.stage)
        ).all())


def status(sessions: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    end = until(sessions)
    snap = latest_quota(sessions)
    active = bool(end and end > now)
    started = cfg.get_time(sessions, STARTED)
    done = _done_since(sessions, started) if active else {}
    return {
        "active": active,
        "until": end.isoformat() if end else None,
        "started_at": started.isoformat() if started else None,
        "cap": cfg.get(sessions, "burn_cap"),
        "steps": list(steps(sessions)),
        "doing": cfg.get_raw(sessions, DOING) if active else None,
        "ends_by": cfg.get_raw(sessions, ENDS_BY) if active else None,
        "last_stop": None if active or not (stopped := cfg.get_time(sessions, STOPPED_AT)) else {
            "reason": cfg.get_raw(sessions, STOP_REASON), "at": stopped.isoformat()},
        "five_hour": snap.five_hour if snap else None,
        # Progress since the start: videos turned into cards, web checks, prototypes.
        "progress": {
            "transcribed": done.get("transcribe", 0),
            "distilled": done.get("distill", 0),
            "dug": done.get("dig", 0),
            "poc": done.get("poc", 0),
            "waiting": _waiting(sessions, ("transcribe", "triage", "distill")) if active else 0,
            "waiting_dig": _waiting(sessions, ("dig", "poc")) if active else 0,
        },
    }


def is_active(sessions: Any, now: datetime | None = None) -> bool:
    end = until(sessions)
    return bool(end and end > (now or datetime.now(UTC)))


def steps(sessions: Any) -> tuple[str, ...]:
    """The steps of the current burn; all of them when none were saved."""
    raw = cfg.get_raw(sessions, STEPS) or ""
    chosen = tuple(s for s in ALL_STEPS if s in raw.split(","))
    return chosen or ALL_STEPS


def start(sessions: Any, now: datetime | None = None,
          chosen: tuple[str, ...] | list[str] | None = None,
          until_max: datetime | None = None) -> dict[str, Any]:
    """Burn until the current 5-hour window resets (or 5 h from now if unknown).

    ``chosen`` picks the steps (see the module doc); None or empty = all of them.
    ``until_max`` ends the burn earlier (the night's end for an auto burn).
    """
    now = now or datetime.now(UTC)
    unknown = set(chosen or ()) - set(ALL_STEPS)
    if unknown:
        raise ValueError(f"unknown burn steps {sorted(unknown)}; expected {ALL_STEPS}")
    cfg.put_raw(sessions, STEPS, ",".join(s for s in ALL_STEPS if s in (chosen or ALL_STEPS)))
    snap = latest_quota(sessions)
    reset = as_utc(snap.five_hour_resets_at) if snap else None
    end = reset if reset and now < reset <= now + WINDOW else now + WINDOW
    ends_by = "window"
    if until_max is not None and until_max < end:
        end, ends_by = until_max, "night"
    cfg.put_raw(sessions, ENDS_BY, ends_by)
    cfg.set_time(sessions, UNTIL, end)
    cfg.set_time(sessions, STARTED, now)
    return status(sessions, now)


def stop(sessions: Any, reason: str = "manual", now: datetime | None = None) -> None:
    """Switch burn off and remember why (cap | limit | window | night | manual)."""
    cfg.set_time(sessions, UNTIL, datetime(1970, 1, 1, tzinfo=UTC))
    cfg.put_raw(sessions, STOP_REASON, reason)
    cfg.set_time(sessions, STOPPED_AT, now)


def night_end(sessions: Any, now: datetime | None = None) -> datetime | None:
    """End (UTC) of the auto-burn night ``now`` falls in; None outside the night.

    The night may cross midnight (e.g. 23 -> 7); equal hours mean no night.
    """
    local = (now or datetime.now(UTC)).astimezone()
    start_h = cfg.get(sessions, "auto_burn_from_hour")
    end_h = cfg.get(sessions, "auto_burn_to_hour")
    if start_h == end_h:
        return None
    inside = start_h <= local.hour < end_h if start_h < end_h else (
        local.hour >= start_h or local.hour < end_h)
    if not inside:
        return None
    end = local.replace(hour=end_h, minute=0, second=0, microsecond=0)
    if end <= local:
        end += timedelta(days=1)
    return end.astimezone(UTC)


def auto_start(sessions: Any, emit: EventFn, now: datetime | None = None) -> str:
    """Start burn by itself at night when the window is closed or not yet full.

    Returns why it did or did not start (for logs and tests).
    """
    now = now or datetime.now(UTC)
    if not cfg.get(sessions, "auto_burn"):
        return "auto:disabled"
    end = night_end(sessions, now)
    if end is None:
        return "auto:day"
    if is_active(sessions, now):
        return "auto:active"
    stopped = cfg.get_time(sessions, STOPPED_AT)
    if (stopped is not None and cfg.get_raw(sessions, STOP_REASON) == "manual"
            and night_end(sessions, stopped) == end):
        return "auto:stopped"  # stopped by hand this night: leave it off until morning
    if end - now < AUTO_MIN_LEFT:
        return "auto:late"
    snap = latest_quota(sessions)
    if snap is not None:
        if snap.seven_day is not None and snap.seven_day >= cfg.get(sessions, "auto_burn_week_max"):
            return "auto:week"
        reset = as_utc(snap.five_hour_resets_at)
        window_open = reset is not None and reset > now
        if window_open and snap.five_hour is not None and snap.five_hour >= cfg.get(sessions, "burn_cap"):
            return "auto:full"
    state = start(sessions, now, chosen=ALL_STEPS, until_max=end)
    emit("burn_started", until=state["until"], cap=state["cap"])
    return "auto:started"


def _waiting(sessions: Any, stages: tuple[str, ...]) -> int:
    with sessions() as session:
        return session.scalar(
            select(func.count()).select_from(PipelineItem)
            .where(PipelineItem.stage.in_(stages), PipelineItem.status.in_(("queued", "running")))
        ) or 0


def _undug(min_score: float):
    """Useful cards scored at least ``min_score`` with no dig row and not dismissed."""
    has_dig = select(PipelineItem.video_id).where(
        or_(PipelineItem.stage == "dig", PipelineItem.status == "removed"))
    dismissed = select(Feedback.video_id).where(Feedback.kind.in_(("down", "trash")))
    return (
        select(Analysis.video_id)
        .join(Video, Video.video_id == Analysis.video_id)
        .where(Analysis.kind == "distill", Analysis.useful.is_(True),
               func.coalesce(Analysis.score, 0) >= min_score,
               Analysis.video_id.not_in(has_dig), Analysis.video_id.not_in(dismissed))
    )


def queue_undug_cards(sessions: Any, limit: int = REFILL_BATCH) -> int:
    """Dig useful cards (score ≥ ``burn_dig_min_score``) that were never dug, best first."""
    min_score = cfg.get(sessions, "burn_dig_min_score")
    with sessions() as session:
        ids = session.scalars(
            _undug(min_score).order_by(Analysis.score.desc().nulls_last()).limit(limit)
        ).all()
    return sum(queue.enqueue(sessions, vid, "dig", priority=BURN_PRIORITY, bypass_limit=True)
               for vid in ids)


def _unprocessed():
    """Listed videos of watched channels that never entered the pipeline."""
    known = select(PipelineItem.video_id)
    return (
        select(Video.video_id)
        .join(WatchedChannel, (WatchedChannel.platform == Video.platform)
              & (WatchedChannel.username == Video.username))
        .where(Video.video_id.not_in(known), open_video())
    )


def plan(sessions: Any, now: datetime | None = None) -> dict[str, Any]:
    """What a burn would do now: shown in the «🔥 Потратить остаток» dialog."""
    now = now or datetime.now(UTC)
    min_score = cfg.get(sessions, "burn_dig_min_score")
    snap = latest_quota(sessions)
    reset = as_utc(snap.five_hour_resets_at) if snap else None
    if reset is not None and reset <= now:
        reset = None  # an old snapshot: the window has already reset
    with sessions() as session:
        undug = session.scalar(select(func.count()).select_from(_undug(min_score).subquery())) or 0
        unprocessed = session.scalar(select(func.count()).select_from(_unprocessed().subquery())) or 0
        channels = session.scalar(select(func.count()).select_from(WatchedChannel)) or 0
    return {
        "undug": undug,
        "dig_min_score": min_score,
        "unprocessed": unprocessed,
        "channels": channels,
        "deep_listing": DEEP_LISTING,
        "five_hour": snap.five_hour if snap else None,
        "resets_at": reset.isoformat() if reset else None,
        "minutes_left": round((reset - now).total_seconds() / 60) if reset else None,
        "cap": cfg.get(sessions, "burn_cap"),
    }


def queue_older_videos(sessions: Any, limit: int = REFILL_BATCH,
                       seen_since: datetime | None = None) -> int:
    """Transcribe already-listed videos of watched channels that never entered the pipeline.

    ``seen_since`` keeps only videos first listed at/after that moment (the ones a
    deeper listing of this burn found).
    """
    query = _unprocessed()
    if seen_since is not None:
        query = query.where(Video.first_seen_at >= seen_since)
    with sessions() as session:
        rows = session.execute(
            query
            .order_by(func.coalesce(Video.posted_at, Video.first_seen_at).desc())
            .limit(limit)
        ).scalars().all()
    return sum(queue.enqueue(sessions, vid, "transcribe", priority=BURN_PRIORITY,
                             bypass_limit=True) for vid in rows)


def next_depth(sessions: Any) -> int | None:
    """The next listing depth: one step deeper than last time; None when the deepest is done."""
    last = int(cfg.get_raw(sessions, DEPTH) or 0)
    return next((d for d in DEPTHS if d > last), None)


def list_deeper(store: service.Store, burn_id: str) -> int:
    """Once per burn: list more of each watched channel so there is old material.
    Every burn that runs dry lists one step deeper (60 -> 200 -> 500 videos per channel)."""
    sessions = store.sessions
    if cfg.get_raw(sessions, LISTED) == burn_id:
        return 0
    depth = next_depth(sessions) or DEPTHS[-1]
    cfg.put_raw(sessions, DOING, f"смотрю каналы глубже: до {depth} видео на канал")
    with sessions() as session:
        channels = [(w.platform, w.username) for w in session.scalars(select(WatchedChannel))]
    for platform, username in channels:
        try:
            service.collect_channel(store, Channel(platform, username), limit=depth)
        except Exception as exc:  # noqa: BLE001 - one blocked channel must not stop the burn
            log.warning("burn: deeper listing of %s:%s failed: %s", platform, username, exc)
    cfg.put_raw(sessions, LISTED, burn_id)
    cfg.put_raw(sessions, DEPTH, str(depth))
    return len(channels)


def scout_when_dry(store: service.Store, burn_id: str) -> bool:
    """Nothing left to process: look for new channels (Russian-speaking first) and give
    each a trial score, in the background, once per burn. New channels never join the
    feed by themselves: the person adds them from «Разведка»."""
    sessions = store.sessions
    if cfg.get_raw(sessions, SCOUTED) == burn_id:
        return False
    cfg.put_raw(sessions, SCOUTED, burn_id)
    cfg.put_raw(sessions, DOING, "своё разобрано: ищу новые каналы, сначала русскоязычные (вкладка «Разведка»)")

    def run() -> None:
        from . import scout  # here: scout imports pipeline, which imports this module
        try:
            if scout.next_queued(store) is None:  # found channels wait first: no new search
                scout.find(store)
            scout.run_queue(store)
            cfg.put_raw(sessions, DOING, "своё разобрано; новые каналы найдены и оценены — смотри «Разведку»")
        except Exception as exc:  # noqa: BLE001 - a failed search must not stop burn
            log.warning("burn: scout failed: %s", exc)
            cfg.put_raw(sessions, DOING, f"своё разобрано; поиск новых каналов не удался: {str(exc)[:120]}")

    _thread(target=run, name="burn-scout", daemon=True).start()
    return True


def tick(store: service.Store, emit: EventFn, now: datetime | None = None) -> str:
    """One step of burn mode (night auto start included). Returns what happened."""
    sessions = store.sessions
    now = now or datetime.now(UTC)
    if not is_active(sessions, now) and auto_start(sessions, emit, now) != "auto:started":
        return "off"
    end = until(sessions)
    snap = latest_quota(sessions)
    cap = cfg.get(sessions, "burn_cap")
    if snap is not None and snap.five_hour is not None and snap.five_hour >= cap:
        stop(sessions, "cap", now)
        emit("burn_done", reason="cap", five_hour=snap.five_hour)
        return "done:cap"
    chosen = steps(sessions)
    added = 0
    if "dig" in chosen and _waiting(sessions, ("dig", "poc")) < REFILL_WHEN_BELOW:
        added += queue_undug_cards(sessions)
    if _waiting(sessions, ("transcribe", "triage", "distill")) < REFILL_WHEN_BELOW:
        # Without «older» only the videos the deeper listing of this burn found go in.
        since = None if "older" in chosen else cfg.get_time(sessions, STARTED)
        older = queue_older_videos(sessions, seen_since=since) if (
            "older" in chosen or "deeper" in chosen) else 0
        if not older and "deeper" in chosen and list_deeper(store, end.isoformat()):
            older = queue_older_videos(sessions, seen_since=since)
        added += older
    if added:
        cfg.put_raw(sessions, DOING, "")
    elif not _waiting(sessions, ("transcribe", "triage", "distill", "dig", "poc")) \
            and scout_when_dry(store, end.isoformat()):
        return "dry:scout"  # dry: everything listed is processed and every good card is dug
    return f"refill:{added}"


def expire(sessions: Any, emit: EventFn, now: datetime | None = None) -> bool:
    """Turn burn mode off once its window has passed (one «done» message)."""
    now = now or datetime.now(UTC)
    end = until(sessions)
    if end and datetime(1970, 1, 2, tzinfo=UTC) < end <= now:
        reason = cfg.get_raw(sessions, ENDS_BY) or "window"
        stop(sessions, reason, now)
        emit("burn_done", reason=reason)
        return True
    return False
