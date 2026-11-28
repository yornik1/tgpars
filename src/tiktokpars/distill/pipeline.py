"""The pipeline: discover -> transcribe -> (triage) -> distill [-> dig -> poc, later steps].

* **discover** lists every channel in ``watched_channels`` (and ONLY those) and
  queues its new videos for transcribe.
* **transcribe** gets the text (subtitles or whisper, ≤20 min of speech); a long
  text goes to triage, a short one straight to distill (triage = ``skipped``).
* **triage** (Haiku) drops what is clearly not worth a card.
* **distill** (Sonnet) writes the card, glues it to similar cards, and queues a
  dig when the card scores at/above ``dig_threshold``.

The daemon runs three lanes, one thread each, so a long Opus dig never holds up
the cards: ``whisper`` (transcribe), ``fast`` (triage, distill), ``opus`` (dig,
poc -- registered by later steps; with no handler the lane idles). The main
thread runs discover, a fourth thread writes the heartbeat.

The daemon holds ``data/tiktok/pipeline.lock`` for its whole life; ``run_once``
does not run while it is held. Every Claude call happens outside a DB
transaction; a stage stores its result and queues the next stage in the SAME
transaction that closes its item, and only if the item is still ``running``
(the person may have removed it meanwhile).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time as _time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import service
from ..db.models import (
    Analysis,
    Feedback,
    LLMCall,
    PipelineItem,
    Video,
    WatchedChannel,
    as_utc,
    open_video,
)
from ..media import TooLongForWhisper
from ..targets import Channel
from . import burn, dedup, dig_sources, main_link, poc, queue, safety, vibe_quota
from . import settings as cfg
from .llm import STAGES, agent_cli_path, extract_json, run_claude
from .notify import STOP_KINDS, error_kind
from .profile import compact_profile
from .prompts import (
    CATEGORIES,
    DIG_SYSTEM,
    DISTILL_SYSTEM,
    POC_REPORT_SYSTEM,
    POC_SYSTEM,
    TRIAGE_SYSTEM,
    dig_message,
    distill_message,
    poc_message,
    poc_report_message,
    triage_message,
)

log = logging.getLogger("tiktokpars.distill.pipeline")

LANES: dict[str, tuple[str, ...]] = {
    "whisper": ("transcribe",),
    "fast": ("triage", "distill"),
    "opus": ("dig",),
    # Prototypes have their own lane with several workers: one takes 3–10 min, and a
    # 🧪 press must not wait behind web checks or other prototypes. The factory's claim
    # keeps two workers off the same video.
    "poc": ("poc",),
}
LANE_WORKERS = {"poc": 3}
STAGE_LANE = {stage: lane for lane, stages in LANES.items() for stage in stages}
ORDER = ("transcribe", "triage", "distill", "dig", "poc")

MAX_WHISPER_SECONDS = 1200
MAX_ATTEMPTS = 3
# A video a person pressed a button on (⭐/🧪/👍 -> bypass_limit) gets more tries: a click
# must end in a result, not in «ошибка» after one bad model answer.
PRESSED_ATTEMPTS = 6
# A broken login or an unpaid subscription stops the lane longer than a rate limit:
# nothing will work until the person acts (Telegram and the page say so).
STOP_PAUSE_S = 1800
BACKLOG_PRIORITY = -10
WHOLE_CHANNEL = 2000  # backlog_n meaning «весь канал» (the TikTok listing's own ceiling)
RELIST_MAX = 10  # later listings only need the newest videos, not the whole backlog again
LISTING_SPAN = timedelta(minutes=30)  # videos seen this close to the latest listing belong to it
# The web «+ Добавить канал» lists the channel itself; while its job runs (marker younger
# than FIRST_LISTING_TTL) the daemon must not do a parallel first listing.
FIRST_LISTING_MARK = "first_listing:{}"
FIRST_LISTING_TTL = timedelta(minutes=30)
FRESH_WINDOW = timedelta(days=2)  # posted at most this long before the channel was added
SYSTEM_PAUSE_S = 600
DISCOVER_RETRY = timedelta(minutes=10)
DAILY_LIMIT_REASON = "дневной лимит"
# A lane paused by a system error, for the web page (the pause itself is in memory).
LANE_PAUSED_UNTIL = "lane_paused_until:"  # + lane -> ISO time
LANE_PAUSE_ERROR = "lane_pause_error:"  # + lane -> error text

EventFn = Callable[..., None]
Handler = Callable[["Pipeline", PipelineItem], None]

# stage -> handler. Later steps add "dig" / "poc" with :func:`register`.
HANDLERS: dict[str, Handler] = {}


def register(stage: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        HANDLERS[stage] = fn
        return fn
    return deco


class SystemFailure(RuntimeError):
    """Claude CLI / account / network is broken: not this item's fault."""


def log_event(kind: str, **data: Any) -> None:
    log.warning("event %s %s", kind, json.dumps(data, ensure_ascii=False, default=str))




def lane_pauses(sessions: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """Lanes paused right now by a system error: ``[{lane, until, error}]``."""
    now = now or datetime.now(UTC)
    rows = []
    for lane in LANES:
        until = cfg.get_time(sessions, LANE_PAUSED_UNTIL + lane)
        if until is not None and until > now:
            rows.append({"lane": lane, "until": until,
                         "error": cfg.get_raw(sessions, LANE_PAUSE_ERROR + lane) or ""})
    return rows


def local_midnight(day: date) -> datetime:
    """Start of a local calendar day, in UTC."""
    return datetime.combine(day, time()).astimezone().astimezone(UTC)


def next_local_midnight(now: datetime | None = None) -> datetime:
    local = (now or datetime.now(UTC)).astimezone()
    return local_midnight(local.date() + timedelta(days=1))


def calls_today(sessions: queue.Sessions, stage: str, now: datetime | None = None) -> int:
    """Successful ``claude`` calls of a stage since local midnight (the daily limit)."""
    local = (now or datetime.now(UTC)).astimezone()
    since = local_midnight(local.date())
    with sessions() as session:
        return session.scalar(
            select(func.count()).select_from(LLMCall)
            # Failed calls (quota refusals, crashes) do not eat the day's ceiling.
            .where(LLMCall.stage == stage, LLMCall.ts >= since, LLMCall.ok.is_(True))
        ) or 0


# --- locks ----------------------------------------------------------------------


def lock_path(store: service.Store) -> Path:
    return Path(store.settings.data_dir) / "pipeline.lock"


def try_lock(path: Path):
    """Take the daemon lock without waiting; an open file (keep it!) or None if held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")  # noqa: SIM115 - held for the caller's whole life
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


# --- helpers ----------------------------------------------------------------------


@dataclass
class VideoContext:
    video: dict[str, Any]
    transcript: str
    profile: str


def _video_dict(video: Video) -> dict[str, Any]:
    return {
        "platform": video.platform, "username": video.username, "title": video.title,
        "description": video.description, "duration": video.duration, "url": video.url,
    }


def _context(store: service.Store, video_id: str) -> VideoContext:
    with store.sessions() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise LookupError(f"video {video_id} is not in the database")
        if not video.transcript_path or not Path(video.transcript_path).exists():
            raise LookupError(f"video {video_id} has no transcript file")
        profile = compact_profile(store.settings.data_dir, session)
        info = _video_dict(video)
        path = video.transcript_path
    return VideoContext(info, Path(path).read_text(encoding="utf-8"), profile)


def _complete(
    sessions: queue.Sessions,
    item: PipelineItem,
    write: Callable[[Session], None] | None = None,
    status: str = "done",
    error: str | None = None,
) -> bool:
    """Close a running item and store its result atomically. False (nothing
    written) when the item stopped being ``running`` meanwhile (🗑 / reset)."""
    with sessions() as session:
        closed = session.execute(
            update(PipelineItem)
            .where(PipelineItem.id == item.id, PipelineItem.status == "running")
            .values(status=status, error=error, updated_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        ).rowcount
        if not closed:
            session.rollback()
            log.info("%s %s was removed while running; result dropped", item.stage, item.video_id)
            return False
        if write is not None:
            write(session)
        session.commit()
        return True


def _has_feedback(session: Session, video_id: str, *kinds: str) -> bool:
    return session.scalar(
        select(Feedback.id).where(Feedback.video_id == video_id, Feedback.kind.in_(kinds)).limit(1)
    ) is not None


def _mark_skipped(session: Session, video_id: str, stage: str, reason: str) -> None:
    """A stage that is deliberately not run (visible in «Очереди» with a reason)."""
    row = session.scalar(
        select(PipelineItem).where(PipelineItem.video_id == video_id, PipelineItem.stage == stage)
    )
    now = datetime.now(UTC)
    if row is None:
        session.add(PipelineItem(video_id=video_id, stage=stage, status="skipped", error=reason,
                                 created_at=now, updated_at=now))
    elif row.status in ("queued", "error"):
        row.status, row.error, row.updated_at = "skipped", reason, now


def _upsert_analysis(session: Session, video_id: str, kind: str, **values: Any) -> Analysis:
    row = session.scalar(
        select(Analysis).where(Analysis.video_id == video_id, Analysis.kind == kind)
    )
    if row is None:
        row = Analysis(video_id=video_id, kind=kind)
        session.add(row)
    for name, value in values.items():
        setattr(row, name, value)
    row.created_at = datetime.now(UTC)
    session.flush()
    return row


def _llm_failed(res) -> Exception:
    return SystemFailure(res.error or "system error") if res.system_error else RuntimeError(
        res.error or "claude call failed")


def _score(value: Any) -> float | None:
    try:
        return max(0.0, min(10.0, float(value)))
    except (TypeError, ValueError):
        return None


def _category(value: Any) -> str:
    return value if value in CATEGORIES else "other"


# --- discover -----------------------------------------------------------------------


def _channel_videos(session: Session, wc: WatchedChannel) -> list[Video]:
    videos = list(session.scalars(
        select(Video).where(Video.platform == wc.platform, Video.username == wc.username,
                            open_video())
    ))
    # Newest first: YouTube's fast listing has no dates, its channel order is reliable --
    # but only within one listing. Later listings take just the newest few videos, so the
    # older ones keep indexes from a deeper, earlier listing: they go after the fresh ones.
    far = datetime.min.replace(tzinfo=UTC)
    big = 1 << 30
    if wc.platform == "youtube":
        latest = max((as_utc(v.last_seen_at) for v in videos if v.last_seen_at), default=None)

        def stale(v: Video) -> bool:
            seen = as_utc(v.last_seen_at)
            return bool(latest and seen and seen < latest - LISTING_SPAN)

        videos.sort(key=lambda v: (stale(v), v.channel_index if v.channel_index is not None else big,
                                   -(as_utc(v.posted_at) or far).timestamp()))
    else:
        videos.sort(key=lambda v: (-(as_utc(v.posted_at) or far).timestamp() if v.posted_at
                                   else float("inf"),
                                   v.channel_index if v.channel_index is not None else big))
    return videos


def _is_new(video: Video, wc: WatchedChannel) -> bool:
    """The «new video» rule (not ``is_new``: a video collected by the web button
    before the daemon saw it still counts)."""
    added = as_utc(wc.added_at)
    if as_utc(video.first_seen_at) < added:
        return False
    if video.posted_at is not None:
        return as_utc(video.posted_at) >= added - FRESH_WINDOW
    return video.channel_index is not None and video.channel_index < wc.backlog_n


def queue_new_videos(store: service.Store, channel_id: int, *, backlog: bool) -> int:
    """Queue a watched channel's new videos for transcribe (plus, once, its backlog)."""
    queued = 0
    with store.sessions() as session:
        wc = session.get(WatchedChannel, channel_id)
        if wc is None:
            return 0
        videos = _channel_videos(session, wc)
        ids = [v.video_id for v in videos]
        known = set(session.scalars(
            select(PipelineItem.video_id).where(PipelineItem.video_id.in_(ids))
        )) if ids else set()
        if backlog:
            for video in videos[: wc.backlog_n]:
                if video.video_id not in known:
                    queued += queue.enqueue_in(session, video.video_id, "transcribe",
                                               priority=BACKLOG_PRIORITY)
                    known.add(video.video_id)
        for video in videos:
            if video.video_id not in known and _is_new(video, wc):
                queued += queue.enqueue_in(session, video.video_id, "transcribe")
                known.add(video.video_id)
        session.commit()
    return queued


def queue_more(store: service.Store, channel_id: int, n: int) -> int:
    """Queue the next ``n`` listed videos of a watched channel that never entered
    the pipeline (newest first), as backlog: «Разобрать ещё 30»."""
    queued = 0
    with store.sessions() as session:
        wc = session.get(WatchedChannel, channel_id)
        if wc is None or n <= 0:
            return 0
        videos = _channel_videos(session, wc)
        ids = [v.video_id for v in videos]
        known = set(session.scalars(
            select(PipelineItem.video_id).where(PipelineItem.video_id.in_(ids))
        )) if ids else set()
        for video in videos:
            if queued >= n:
                break
            if video.video_id not in known:
                queued += queue.enqueue_in(session, video.video_id, "transcribe",
                                           priority=BACKLOG_PRIORITY)
        session.commit()
    return queued


def discover(
    store: service.Store,
    *,
    now: datetime | None = None,
    force: bool = False,
    retry_after: dict[int, datetime] | None = None,
) -> dict[str, int]:
    """List the due watched channels and queue their new videos.

    Only ``watched_channels`` is read: channels that appeared through research
    or «Текст по ссылке» are never listed. ``retry_after`` (kept by the daemon)
    stops a failing first listing from being retried every minute.
    """
    now = as_utc(now) or datetime.now(UTC)
    every = timedelta(minutes=cfg.get(store.sessions, "discover_every_min"))
    retry_after = {} if retry_after is None else retry_after
    with store.sessions() as session:
        channels = [(wc.id, wc.platform, wc.username, wc.backlog_n, as_utc(wc.last_discover_at))
                    for wc in session.scalars(select(WatchedChannel).order_by(WatchedChannel.id))]
    summary = {"channels": 0, "queued": 0, "failed": 0}
    for wc_id, platform, username, backlog_n, last in channels:
        due = force or last is None or last + every <= now
        if not due or retry_after.get(wc_id, now) > now:
            continue
        first = last is None
        if first:
            mark = cfg.get_time(store.sessions, FIRST_LISTING_MARK.format(wc_id))
            if mark and mark > now - FIRST_LISTING_TTL:
                continue  # the web job is listing it right now
        summary["channels"] += 1
        failed = False
        try:
            relist = backlog_n if first else min(backlog_n, RELIST_MAX)
            results = service.collect_channel(
                store, Channel(platform, username), limit=relist + 3)
            failed = bool(results) and all(r.error for r in results)
        except Exception as exc:  # noqa: BLE001 - one broken channel must not stop the rest
            log.error("discover %s:@%s failed: %s", platform, username, exc)
            failed = True
        if failed:
            summary["failed"] += 1
            retry_after[wc_id] = now + DISCOVER_RETRY
            if first:  # keep the one-time backlog for a listing that works
                continue
        retry_after.pop(wc_id, None)
        summary["queued"] += queue_new_videos(store, wc_id, backlog=first)
        with store.sessions() as session:
            wc = session.get(WatchedChannel, wc_id)
            if wc is not None:
                wc.last_discover_at = now
                session.commit()
    if summary["channels"]:
        cfg.set_time(store.sessions, cfg.LAST_DISCOVER_AT, now)
        log.info("discover: %s", summary)
    return summary


# --- stages -------------------------------------------------------------------------


# yt-dlp refusals that no retry fixes: the video is skipped, not counted as an error.
CLOSED_VIDEO = (
    ("members-only", "только для спонсоров канала"),
    ("Private video", "приватное видео"),
    ("video has been removed", "видео удалено"),
)


def closed_video_reason(error: str) -> str | None:
    for marker, reason in CLOSED_VIDEO:
        if marker.lower() in (error or "").lower():
            return reason
    return None


def mark_closed(sessions: Any, video_id: str) -> None:
    """Hide a video we cannot watch from every list (see ``open_video``)."""
    with sessions() as session:
        video = session.get(Video, video_id)
        if video is not None and video.availability is None:
            video.availability = "closed"
            session.commit()


@register("transcribe")
def handle_transcribe(pipe: Pipeline, item: PipelineItem) -> None:
    sessions = pipe.store.sessions
    try:
        transcript = service.transcribe(
            pipe.store, item.video_id, max_whisper_seconds=MAX_WHISPER_SECONDS)
    except TooLongForWhisper:
        _complete(sessions, item, status="skipped", error="длинное видео без субтитров")
        return
    except Exception as exc:  # only closed videos are handled here; the rest is re-raised
        reason = closed_video_reason(str(exc))
        if reason is None:
            raise
        mark_closed(sessions, item.video_id)
        _complete(sessions, item, status="skipped", error=reason)
        return
    text = (transcript.text or "").strip()
    if not text or transcript.source.endswith("(no speech)"):
        _complete(sessions, item, status="skipped", error="нет речи")
        return
    min_chars = cfg.get(sessions, "triage_min_chars")

    def write(session: Session) -> None:
        if len(text) > min_chars:
            queue.enqueue_in(session, item.video_id, "triage", priority=item.priority)
        else:
            _mark_skipped(session, item.video_id, "triage", "короткий текст")
            queue.enqueue_in(session, item.video_id, "distill", priority=item.priority)

    _complete(sessions, item, write)


@register("triage")
def handle_triage(pipe: Pipeline, item: PipelineItem) -> None:
    ctx = _context(pipe.store, item.video_id)
    res = run_claude(
        pipe.store, "triage", triage_message(ctx.video, ctx.transcript, ctx.profile),
        system=TRIAGE_SYSTEM, video_id=item.video_id,
    )
    if not res.ok:
        raise _llm_failed(res)
    data = res.data or {}
    useful = bool(data.get("useful"))

    def write(session: Session) -> None:
        _upsert_analysis(
            session, item.video_id, "triage", model="haiku",
            json=json.dumps(data, ensure_ascii=False), useful=useful,
            category=_category(data.get("category")), headline=data.get("one_line"),
        )
        if useful:
            queue.enqueue_in(session, item.video_id, "distill", priority=item.priority)

    _complete(pipe.store.sessions, item, write)


@register("distill")
def handle_distill(pipe: Pipeline, item: PipelineItem) -> None:
    sessions = pipe.store.sessions
    if pipe.over_daily_limit(item, "distill"):
        return
    ctx = _context(pipe.store, item.video_id)
    res = run_claude(
        pipe.store, "distill", distill_message(ctx.video, ctx.transcript, ctx.profile),
        system=DISTILL_SYSTEM, video_id=item.video_id,
    )
    if not res.ok:
        raise _llm_failed(res)
    data = res.data or {}
    if not isinstance(data.get("headline"), str) or not data["headline"].strip():
        # Not a card (a stray inner object, a wrong schema): retry, never store it.
        raise RuntimeError(f"distill answer is not a card (keys: {sorted(data)[:8]})")
    useful = bool(data.get("useful"))
    score = _score(data.get("score"))
    headline = data.get("headline")
    threshold = cfg.get(sessions, "dig_threshold")
    interest = _score(data.get("interest"))
    plan = data.get("dig_plan") if isinstance(data.get("dig_plan"), dict) else {}
    # Раскопка: an interesting topic with something hidden or unchecked is dug even when
    # the video itself is thin (a hidden link is exactly what lowers its score).
    dig_hidden = bool(plan.get("worth")) and interest is not None \
        and interest >= cfg.get(sessions, "dig_interest_min")
    card: dict[str, int] = {}

    def write(session: Session) -> None:
        row = _upsert_analysis(
            session, item.video_id, "distill", model="sonnet",
            json=json.dumps(data, ensure_ascii=False), useful=useful,
            category=_category(data.get("category")), score=score, headline=headline,
            cluster_id=None, embedding=None,
        )
        card["id"] = row.id
        if _has_feedback(session, item.video_id, "star", "poc"):
            # ⭐/🧪 pressed before the card existed: dig regardless of the score.
            queue.enqueue_in(session, item.video_id, "dig", bypass_limit=True)
        elif (useful and score is not None and score >= threshold) or dig_hidden:
            queue.enqueue_in(session, item.video_id, "dig", priority=item.priority)

    if not _complete(sessions, item, write):
        return
    cluster_id = None
    try:
        cluster_id = dedup.assign_cluster(
            sessions, card["id"], pipe.embedder, cfg.get(sessions, "dedup_threshold"))
    except Exception as exc:  # noqa: BLE001 - the card is stored; clustering can wait
        log.warning("clustering %s failed: %s", item.video_id, exc)
    pipe.emit("card_ready", video_id=item.video_id, headline=headline, score=score,
              useful=useful, cluster_id=cluster_id)


@register("dig")
def handle_dig(pipe: Pipeline, item: PipelineItem) -> None:
    """Opus with WebSearch/WebFetch checks the card: claims, scam risk, repos, PoC idea."""
    sessions = pipe.store.sessions
    if pipe.over_daily_limit(item, "dig"):
        return
    with sessions() as session:
        video = session.get(Video, item.video_id)
        card = session.scalar(select(Analysis).where(
            Analysis.video_id == item.video_id, Analysis.kind == "distill"))
        if video is None or card is None:
            raise LookupError(f"video {item.video_id} has no distill card to dig")
        info = _video_dict(video)
        posted_at = video.posted_at
        profile = compact_profile(pipe.store.settings.data_dir, session)
        card_data = json.loads(card.json or "{}")
        headline = card.headline
        thumb, media, duration = video.thumb_path, video.media_path, video.duration
        title_desc = (video.title or "", video.description or "")
        transcript = ""
        if video.transcript_path and Path(video.transcript_path).exists():
            transcript = Path(video.transcript_path).read_text(encoding="utf-8", errors="replace")
    # What is written on screen (thumbnail, frames), read by the Mac itself: names like
    # «G0DM0D3» are often only there, and speech recognition mishears them.
    screen = main_link.screen_text(thumb, media, Path(pipe.store.settings.llm_cwd), duration)
    # Cheap sources first (author's Telegram, frames, GitHub); a confirmed find lets a
    # cheaper model just check it instead of Opus searching the web from scratch.
    evidence = dig_sources.gather(pipe.store, item.video_id, card_data)
    dig_model = "sonnet" if evidence.confirmed else STAGES["dig"].model
    found = evidence.as_text()
    if screen:
        found += ("\n\n## Текст с экрана видео (распознан на Mac, без модели; названия сверяй с ним "
                  f"буква в букву)\n{screen[:3000]}")
    res = run_claude(
        pipe.store, "dig", dig_message(info, card_data, profile, found.strip()),
        system=DIG_SYSTEM, video_id=item.video_id, model=dig_model,
    )
    if not res.ok:
        raise _llm_failed(res)
    data = res.data or {}
    merged = list(evidence.refs)
    seen = {(r.get("url") or "").rstrip("/").lower() for r in merged}
    for r in data.get("refs") or []:
        if isinstance(r, dict) and r.get("url") and r["url"].rstrip("/").lower() not in seen:
            merged.append({"title": r.get("title") or r["url"], "url": r["url"],
                           "source": r.get("source") or "web", "where": None})
            seen.add(r["url"].rstrip("/").lower())
    data["refs"] = merged
    data["dig_sources"] = evidence.as_json()
    data["screen_text"] = screen[:2000]
    # The main link must be what the video shows: checked letter by letter, fixed from
    # the screen when the model picked a look-alike (ClawGod for G0DM0D3, 2026-11-27).
    try:
        main_link.settle(data, screen, *title_desc, transcript)
    except Exception as exc:  # noqa: BLE001 - offline GitHub must not lose the dig
        log.warning("main link check %s failed: %s", item.video_id, exc)
    # Is the code from the video safe? A quick look at each GitHub link (no cloning).
    try:
        data["repo_check"] = safety.check_links(poc.video_links(data))
    except Exception as exc:  # noqa: BLE001 - a failed check must not lose the dig
        log.warning("repo check %s failed: %s", item.video_id, exc)

    def write(session: Session) -> None:
        _upsert_analysis(
            session, item.video_id, "dig", model=dig_model,
            json=json.dumps(data, ensure_ascii=False), headline=headline,
        )
        if _has_feedback(session, item.video_id, "poc"):
            # 🧪 pressed before the dig existed: build the prototype now. Prototypes
            # are built only on this button (a press is never paused by poc_enabled).
            queue.enqueue_in(session, item.video_id, "poc", bypass_limit=True)

    if _complete(sessions, item, write):
        pipe.emit("dig_ready", video_id=item.video_id, headline=headline,
                  verdict=data.get("verdict"), url=info.get("url"), links=poc.video_links(data),
                  posted_at=posted_at, poc_worth=bool(data.get("poc_worth")))


@register("poc")
def handle_poc(pipe: Pipeline, item: PipelineItem) -> None:
    """Opus writes a prototype into prototypes/NNN-slug/ (Read/Write/Edit only, no Bash)."""
    sessions = pipe.store.sessions
    if not item.bypass_limit and not cfg.get(sessions, "poc_enabled"):
        # The pause holds back queued-by-the-system prototypes only; 🧪 always builds.
        _complete(sessions, item, status="skipped", error="прототипы на паузе")
        return
    if pipe.over_daily_limit(item, "poc"):
        return
    with sessions() as session:
        cards = {a.kind: a for a in session.scalars(
            select(Analysis).where(Analysis.video_id == item.video_id))}
        if "distill" not in cards:
            raise LookupError(f"video {item.video_id} has no distill card for a PoC")
        card = json.loads(cards["distill"].json or "{}")
        dig = json.loads(cards["dig"].json or "{}") if "dig" in cards else {}
        headline = cards["distill"].headline
        previous = json.loads(cards["poc"].json or "{}").get("report") if "poc" in cards else None
    factory = poc.Factory(pipe.store.settings)
    claim = factory.claim(item.video_id, headline, pitch=dig.get("poc_brief") or headline or "")
    claim.folder.mkdir(parents=True, exist_ok=True)
    factory.mark(claim.slug, "building")
    # The files on disk are the result; the closing JSON is a nice-to-have, so no
    # JSON retry (that would rebuild the whole prototype).
    res = run_claude(
        pipe.store, "poc", poc_message(card, dig, previous), system=POC_SYSTEM,
        video_id=item.video_id, cwd=str(claim.folder), expect_json=False,
    )
    if not res.ok:
        raise _llm_failed(res)
    check = run_poc_check(claim.folder, agent_cli_path(pipe.store.settings))
    files = sorted(p.name for p in claim.folder.rglob("*") if p.is_file())
    summary = extract_json(res.text or "") or {"summary": (res.text or "")[:500]}
    result = {**summary, "path": str(claim.folder), "slug": claim.slug,
              "factory_id": claim.id, "files_on_disk": files}
    if check:
        result["check"] = check

    def write(session: Session) -> None:
        _upsert_analysis(session, item.video_id, "poc", model="opus",
                         json=json.dumps(result, ensure_ascii=False), headline=headline)

    if _complete(sessions, item, write):
        factory.mark(claim.slug, "built" if files else "parked")
        title, what, _ = poc.readme_bits(claim.folder)
        report = make_poc_report(pipe.store, item.video_id) or {}
        pipe.emit("poc_ready", video_id=item.video_id, headline=headline, path=str(claim.folder),
                  slug=claim.slug, title=summary.get("title") or title,
                  result=summary.get("result") or what or summary.get("summary") or "",
                  report=report, links=poc.video_links(dig, report),
                  code_check=safety.scan_code(claim.folder))


def recheck_poc(store: service.Store, video_id: str) -> dict[str, Any] | None:
    """«↻ Проверить заново»: run the prototype's check.py again, then a fresh report."""
    with store.sessions() as session:
        row = session.scalar(select(Analysis).where(Analysis.video_id == video_id,
                                                    Analysis.kind == "poc"))
        data = json.loads(row.json or "{}") if row else {}
    folder = Path(data.get("path") or "")
    if not folder.is_dir():
        raise LookupError(f"у видео {video_id} нет прототипа")
    check = run_poc_check(folder, agent_cli_path(store.settings))
    if check:
        with store.sessions() as session:
            row = session.scalar(select(Analysis).where(Analysis.video_id == video_id,
                                                        Analysis.kind == "poc"))
            stored = json.loads(row.json or "{}")
            stored["check"] = check
            row.json = json.dumps(stored, ensure_ascii=False)
            session.commit()
    return make_poc_report(store, video_id)


POC_STATUS = ("real", "partial", "demo")
POC_CHECK_TIMEOUT_S = 600
# What check.py may see: enough to find and use the logged-in claude/vibe CLIs, no keys.
_CHECK_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER")


def run_poc_check(folder: Path, path: str | None = None) -> dict[str, Any] | None:
    """Run the prototype's own ``check.py`` once right after the build, so it opens with a
    real answer (``result.json``). None when there is no check.py."""
    script = folder / "check.py"
    if not script.is_file():
        return None
    env = {k: os.environ[k] for k in _CHECK_ENV_KEEP if k in os.environ}
    if path:
        env["PATH"] = path
    env["VIBE_SESSION_LOGGING__ENABLED"] = "false"  # no Vibe journals from prototypes either
    started = _time.monotonic()
    try:
        proc = subprocess.run([sys.executable, "check.py"], cwd=folder, env=env, text=True, check=False,
                              capture_output=True, timeout=POC_CHECK_TIMEOUT_S, stdin=subprocess.DEVNULL)
        ok, out = proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        ok, out = False, f"{exc.stdout or ''}\nне уложился в {POC_CHECK_TIMEOUT_S // 60} минут"
    except OSError as exc:
        ok, out = False, f"не запустился: {exc}"
    log.info("poc check %s: ok=%s in %.0fs", folder.name, ok, _time.monotonic() - started)
    return {"ok": ok, "seconds": round(_time.monotonic() - started),
            "output": out.strip()[-3000:], "has_result": (folder / "result.json").exists()}


def make_poc_report(store: service.Store, video_id: str) -> dict[str, Any] | None:
    """An honest plain-language report on a built prototype (question, answer, real or demo),
    stored in its «poc» analysis as ``report``. None when it could not be written."""
    sessions = store.sessions
    with sessions() as session:
        cards = {a.kind: a for a in session.scalars(
            select(Analysis).where(Analysis.video_id == video_id))}
    if "poc" not in cards:
        return None
    data = json.loads(cards["poc"].json or "{}")
    folder = Path(data.get("path") or "")
    if not (folder / "README.md").exists() and not (folder / "server.py").exists():
        return None
    card = json.loads(cards["distill"].json or "{}") if "distill" in cards else {}
    card.setdefault("headline", cards["distill"].headline if "distill" in cards else "")
    dig = json.loads(cards["dig"].json or "{}") if "dig" in cards else {}
    check = data.get("check") or {}
    check_text = ("" if not check else
                  f"{'успешно' if check.get('ok') else 'С ОШИБКОЙ'} за {check.get('seconds')} с; "
                  f"вывод:\n{check.get('output', '')}")
    res = run_claude(store, "poc_report", poc_report_message(card, dig, folder, check_text),
                     system=POC_REPORT_SYSTEM, video_id=video_id)
    report = res.data if res.ok and isinstance(res.data, dict) else None
    if not report or not report.get("answer"):
        log.warning("poc report %s failed: %s", video_id, res.error)
        return None
    report = {
        "question": str(report.get("question") or "")[:300],
        "status": report.get("status") if report.get("status") in POC_STATUS else "demo",
        "answer": str(report.get("answer") or "")[:500],
        "how": [str(x)[:200] for x in (report.get("how") or []) if x][:5],
        "real": str(report.get("real") or "")[:300],
        "fake": str(report.get("fake") or "")[:400],
        "use": str(report.get("use") or "")[:300],
        "at": datetime.now(UTC).isoformat(timespec="seconds"),  # the bar says how fresh it is
    }
    with sessions() as session:
        row = session.scalar(select(Analysis).where(Analysis.video_id == video_id,
                                                    Analysis.kind == "poc"))
        stored = json.loads(row.json or "{}")
        old = stored.get("report") or {}
        for key in ("source_url", "source_title"):  # the video's repo, set by hand, survives a rewrite
            if old.get(key):
                report[key] = old[key]
        stored["report"] = report
        row.json = json.dumps(stored, ensure_ascii=False)
        session.commit()
    return report


# --- the runner ---------------------------------------------------------------------


class Pipeline:
    """Runs stage handlers over the queue: as daemon lanes or one synchronous pass."""

    def __init__(
        self,
        store: service.Store,
        *,
        on_event: EventFn | None = None,
        embedder: dedup.Embedder | None = None,
        idle_sleep: float = 30.0,
        heartbeat_every: float = 30.0,
        discover_every: float = 60.0,
        system_pause: float = SYSTEM_PAUSE_S,
    ) -> None:
        self.store = store
        self.on_event = on_event or log_event
        self._embedder = embedder
        self.idle_sleep = idle_sleep
        self.heartbeat_every = heartbeat_every
        self.discover_every = discover_every
        self.system_pause = system_pause
        self.handlers: dict[str, Handler] = dict(HANDLERS)
        self.stop = threading.Event()
        self.paused_until: dict[str, float] = {}
        self._pause_shown: set[str] = set()  # lanes whose pause is stored for the web page
        self._limit_noticed: set[tuple[str, date]] = set()
        self._discover_retry: dict[int, datetime] = {}
        self._lock = threading.Lock()

    @property
    def embedder(self) -> dedup.Embedder:
        if self._embedder is None:
            self._embedder = dedup.default_embedder()
        return self._embedder

    def emit(self, kind: str, **data: Any) -> None:
        try:
            self.on_event(kind, **data)
        except Exception as exc:  # noqa: BLE001 - a broken notifier must not stop the pipeline
            log.warning("on_event(%s) failed: %s", kind, exc)

    # -- limits / pauses

    def over_daily_limit(self, item: PipelineItem, stage: str) -> bool:
        """Defer the item to the next local midnight when the stage's daily
        ceiling is reached (⭐/🧪 items bypass it). True when deferred."""
        limit = cfg.get(self.store.sessions, f"limit_{stage}")
        if item.bypass_limit or not limit or burn.is_active(self.store.sessions):
            return False
        if calls_today(self.store.sessions, stage) < limit:
            return False
        until = next_local_midnight()
        queue.defer(self.store.sessions, item.id, until, DAILY_LIMIT_REASON)
        key = (stage, datetime.now().astimezone().date())
        with self._lock:
            first = key not in self._limit_noticed
            self._limit_noticed.add(key)
        if first:
            self.emit("daily_limit", stage=stage, limit=limit, until=until)
        return True

    def lane_paused(self, lane: str) -> float:
        """Seconds left of a lane's pause after a system error (0 = running)."""
        return max(0.0, self.paused_until.get(lane, 0.0) - _time.monotonic())

    # -- one item

    def process(self, item: PipelineItem) -> None:
        sessions = self.store.sessions
        handler = self.handlers.get(item.stage)
        max_attempts = PRESSED_ATTEMPTS if item.bypass_limit else MAX_ATTEMPTS
        if item.attempts > max_attempts:
            # recover_running keeps attempts: this video killed the worker repeatedly.
            reason = "воркер падал на этом видео"
            queue.finish(sessions, item.id, "error", reason)
            self.emit("item_error", stage=item.stage, video_id=item.video_id, error=reason)
            return
        if handler is None:
            queue.finish(sessions, item.id, "error", f"нет обработчика этапа {item.stage}")
            return
        lane = STAGE_LANE.get(item.stage, item.stage)
        try:
            handler(self, item)
            if lane in self._pause_shown:  # the lane works again: drop its pause from the web page
                self._pause_shown.discard(lane)
                cfg.set_time(sessions, LANE_PAUSED_UNTIL + lane)
            self.emit("item_processed", stage=item.stage, video_id=item.video_id)
        except SystemFailure as exc:
            queue.fail(sessions, item.id, str(exc), system=True)
            stop = error_kind(str(exc)) in STOP_KINDS
            pause = max(self.system_pause, STOP_PAUSE_S) if stop else self.system_pause
            self.paused_until[lane] = _time.monotonic() + pause
            cfg.set_time(sessions, LANE_PAUSED_UNTIL + lane,
                         datetime.now(UTC) + timedelta(seconds=pause))
            cfg.put_raw(sessions, LANE_PAUSE_ERROR + lane, str(exc)[:300])
            self._pause_shown.add(lane)
            log.error("system error in %s (lane %s paused %ds): %s",
                      item.stage, lane, pause, exc)
            self.emit("system_error", stage=item.stage, lane=lane, video_id=item.video_id,
                      error=str(exc), backend=self.store.settings.llm_backend)
            if burn.is_active(sessions) and error_kind(str(exc)) == "rate":
                burn.stop(sessions, "limit")
                self.emit("burn_done", reason="limit")
        except Exception as exc:  # noqa: BLE001 - an item's failure must not kill the lane
            error = f"{type(exc).__name__}: {exc}"
            log.warning("%s %s failed: %s", item.stage, item.video_id, error)
            queue.fail(sessions, item.id, error, max_attempts=max_attempts)
            with sessions() as session:
                status = session.scalar(
                    select(PipelineItem.status).where(PipelineItem.id == item.id))
            if status == "error":
                self.emit("item_error", stage=item.stage, video_id=item.video_id, error=error)

    def claim_next(self, stages: tuple[str, ...], start: int = 0) -> tuple[PipelineItem, int] | None:
        """Fair order: begin at ``start`` and rotate, so no stage of a lane starves."""
        for k in range(len(stages)):
            idx = (start + k) % len(stages)
            item = queue.claim(self.store.sessions, stages[idx])
            if item is not None:
                return item, idx
        return None

    # -- daemon threads

    def lane_loop(self, lane: str) -> None:
        nxt = 0
        while not self.stop.is_set():
            pause = self.lane_paused(lane)
            if pause:
                self.stop.wait(min(pause, self.idle_sleep))
                continue
            stages = tuple(s for s in LANES[lane] if s in self.handlers)
            try:
                got = self.claim_next(stages, nxt) if stages else None
            except Exception as exc:  # noqa: BLE001 - e.g. a locked DB: try again later
                log.error("lane %s: claim failed: %s", lane, exc)
                got = None
            if got is None:
                self.stop.wait(self.idle_sleep)
                continue
            item, idx = got
            nxt = idx + 1
            self.process(item)

    def heartbeat_loop(self) -> None:
        while not self.stop.is_set():
            try:
                cfg.set_time(self.store.sessions, cfg.HEARTBEAT)
            except Exception as exc:  # noqa: BLE001
                log.warning("heartbeat failed: %s", exc)
            self.stop.wait(self.heartbeat_every)

    def start_threads(self) -> list[threading.Thread]:
        threads = [threading.Thread(target=self.heartbeat_loop, name="heartbeat", daemon=True)]
        threads += [threading.Thread(target=self.lane_loop, args=(lane,),
                                     name=f"lane-{lane}" + (f"-{n + 1}" if n else ""), daemon=True)
                    for lane in LANES for n in range(LANE_WORKERS.get(lane, 1))]
        for t in threads:
            t.start()
        return threads

    def discover_loop(self) -> None:
        while not self.stop.is_set():
            try:
                discover(self.store, retry_after=self._discover_retry)
            except Exception as exc:  # noqa: BLE001 - keep the daemon alive
                log.error("discover failed: %s", exc)
            try:
                if not burn.expire(self.store.sessions, self.emit):
                    state = burn.tick(self.store, self.emit)
                    if state != "off":
                        log.info("burn: %s", state)
            except Exception as exc:  # noqa: BLE001 - keep the daemon alive
                log.error("burn tick failed: %s", exc)
            self.stop.wait(self.discover_every)

    # -- one synchronous pass

    def run_pass(
        self, max_per_stage: int | None = None, stages: tuple[str, ...] | None = None
    ) -> dict[str, int]:
        done: dict[str, int] = {}
        for stage in ORDER:
            if (stages and stage not in stages) or stage not in self.handlers:
                continue
            lane = STAGE_LANE[stage]
            n = 0
            while max_per_stage is None or n < max_per_stage:
                if self.lane_paused(lane):
                    break
                item = queue.claim(self.store.sessions, stage)
                if item is None:
                    break
                self.process(item)
                n += 1
            done[stage] = n
        return done


@contextlib.contextmanager
def daemon_lock(store: service.Store) -> Iterator[bool]:
    """Hold the pipeline lock for the block; yields False when someone else holds it."""
    fh = try_lock(lock_path(store))
    try:
        yield fh is not None
    finally:
        if fh is not None:
            fh.close()


def run_once(
    store: service.Store,
    max_per_stage: int | None = None,
    stages: tuple[str, ...] | list[str] | None = None,
    *,
    discover_first: bool | None = None,
    on_event: EventFn | None = None,
    embedder: dedup.Embedder | None = None,
) -> dict[str, int] | None:
    """Process what is queued, synchronously, then return (None = the daemon runs).

    Without ``stages`` it first runs discover for the channels that are due.
    """
    stages = tuple(stages) if stages else None
    with daemon_lock(store) as locked:
        if not locked:
            print("демон работает")
            return None
        queue.recover_running(store.sessions)
        if discover_first if discover_first is not None else stages is None:
            discover(store)
        pipe = Pipeline(store, on_event=on_event, embedder=embedder)
        return pipe.run_pass(max_per_stage, stages)


def run_daemon(
    store: service.Store, *, on_event: EventFn | None = None, pipe: Pipeline | None = None
) -> int:
    """Run until SIGTERM/SIGINT. Exit code 1 when another daemon holds the lock."""
    with daemon_lock(store) as locked:
        if not locked:
            log.error("another pipeline daemon holds %s", lock_path(store))
            return 1
        recovered = queue.recover_running(store.sessions)
        if recovered:
            log.info("recovered %d items left running by a killed run", recovered)
        pipe = pipe or Pipeline(store, on_event=on_event)
        if store.settings.llm_backend == "vibe":
            # Supersede the last Claude quota snapshot with the Vibe budget at once.
            q = vibe_quota.record(store.sessions)
            log.info("llm backend vibe: month %d/%d tokens, 5h window %d/%d",
                     q["month_used"], q["month_budget"], q["window_used"], q["window_budget"])

        def _stop(signum, _frame) -> None:
            log.info("signal %s: stopping", signum)
            pipe.stop.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
        threads = pipe.start_threads()
        log.info("pipeline daemon started (pid lock %s)", lock_path(store))
        pipe.discover_loop()
        for t in threads:
            t.join(timeout=5)
        log.info("pipeline daemon stopped")
        return 0
