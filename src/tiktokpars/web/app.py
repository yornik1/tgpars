"""Local web UI: enter a channel, browse its videos, download them, get transcripts.

Binds to 127.0.0.1 only. Long operations (channel listing, downloads, Whisper)
run as background jobs that the page polls, so a request never hangs on them.

    tiktokpars-web            # http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import Settings, load_settings
from ..db.models import (
    Account,
    Analysis,
    PipelineItem,
    QuotaSnapshot,
    Video,
    WatchedChannel,
    iso_utc,
)
from ..distill import burn, feed, queue
from ..distill import settings as cfg
from ..distill.profile import read_profile, write_profile
from ..distill.prompts import CATEGORY_LABELS
from ..distill.usage import usage_report
from ..service import (
    Store,
    collect_channel,
    delete_channel,
    delete_videos,
    download,
    list_videos,
    transcribe,
)
from ..targets import parse_channel, parse_video

log = logging.getLogger("tiktokpars.web")
INDEX_HTML = Path(__file__).with_name("index.html")


# --- background jobs ----------------------------------------------------------


class JobError(Exception):
    """Failure whose message is meant for the person, shown without a type prefix."""


@dataclass
class Job:
    id: str
    kind: str  # collect | download | transcript
    key: str  # what it works on; one running job per (kind, key)
    label: str
    status: str = "running"  # running | done | error
    result: Any = None
    error: str | None = None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    # Batch jobs: the videos they cover and which are finished, so the page
    # can show "7/30" and a spinner on exactly the cards still waiting.
    ids: list[str] = field(default_factory=list)
    done_ids: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "key": self.key, "label": self.label,
            "status": self.status, "result": self.result, "error": self.error,
            "seconds": round((self.finished or time.time()) - self.started, 1),
            "ids": self.ids, "done_ids": self.done_ids, "failed": self.failed,
        }


class Jobs:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._pools = {
            "collect": ThreadPoolExecutor(3, thread_name_prefix="collect"),
            "download": ThreadPoolExecutor(2, thread_name_prefix="download"),
            # Whisper uses the whole GPU; two at once only makes both slower.
            "transcript": ThreadPoolExecutor(1, thread_name_prefix="whisper"),
        }

    def submit(
        self, kind: str, key: str, label: str, fn: Callable[[Job], Any],
        ids: list[str] | None = None,
    ) -> Job:
        with self._lock:
            for job in self._jobs.values():
                if job.kind == kind and job.key == key and job.status == "running":
                    return job
            job = Job(uuid.uuid4().hex[:12], kind, key, label, ids=list(ids or []))
            self._jobs[job.id] = job

        def run() -> None:
            try:
                job.result = fn(job)
                job.status = "done"
            except JobError as exc:  # already a readable message
                log.warning("job %s failed: %s", job.label, exc)
                job.error = str(exc)
                job.status = "error"
            except Exception as exc:
                log.exception("job %s failed", job.label)
                job.error = f"{type(exc).__name__}: {exc}"
                job.status = "error"
            finally:
                job.finished = time.time()

        self._pools[kind].submit(run)
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def recent(self, seconds: float = 600) -> list[Job]:
        cutoff = time.time() - seconds
        return [j for j in self._jobs.values() if j.status == "running" or (j.finished or 0) > cutoff]


# --- serialisation --------------------------------------------------------------


def _inside(path: str | None, root: str) -> bool:
    if not path:
        return False
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve()) and Path(path).exists()
    except OSError:
        return False


def video_json(v: Video, settings: Settings) -> dict[str, Any]:
    has_thumb = _inside(v.thumb_path, settings.data_dir)
    return {
        "video_id": v.video_id,
        "platform": v.platform,
        "username": v.username,
        "url": v.url,
        "title": v.title,
        "description": v.description,
        "hashtags": [t for t in (v.hashtags or "").split(",") if t],
        "posted_at": v.posted_at.isoformat() if v.posted_at else None,
        "duration": v.duration,
        "views": v.views,
        "likes": v.likes,
        "comments": v.comments,
        "shares": v.shares,
        "saves": v.saves,
        "thumb": f"/files/thumb/{v.video_id}" if has_thumb else v.thumbnail_url,
        "has_media": _inside(v.media_path, settings.data_dir),
        "has_transcript": bool(v.transcript_path and Path(v.transcript_path).exists()),
        "transcript_source": v.transcript_source,
    }


def account_json(a: Account, count: int) -> dict[str, Any]:
    return {
        "platform": a.platform,
        "username": a.username,
        "nickname": a.nickname,
        "followers": a.followers,
        "total_likes": a.total_likes,
        "videos": count,
        "updated_at": a.updated_at.isoformat() if a.updated_at else None,
    }


# --- feed pipeline ----------------------------------------------------------------

# The daemon writes its heartbeat every 30 s; three missed beats = not running.
WORKER_ALIVE_S = 90
PROFILE_MAX_CHARS = 20_000
UNDO_KINDS = ("up", "down", "star")




def quota_json(session: Session) -> dict[str, Any] | None:
    snap = session.scalars(select(QuotaSnapshot).order_by(QuotaSnapshot.ts.desc()).limit(1)).first()
    if snap is None:
        return None
    return {
        "ts": iso_utc(snap.ts), "five_hour": snap.five_hour, "seven_day": snap.seven_day,
        "five_hour_resets_at": iso_utc(snap.five_hour_resets_at),
        "seven_day_resets_at": iso_utc(snap.seven_day_resets_at),
    }


def worker_json(sessions: Any) -> dict[str, Any]:
    beat = cfg.get_time(sessions, cfg.HEARTBEAT)
    age = None if beat is None else round((datetime.now(UTC) - beat).total_seconds(), 1)
    return {"heartbeat": iso_utc(beat), "heartbeat_age_s": age,
            "worker_alive": age is not None and age < WORKER_ALIVE_S}


def item_json(item: PipelineItem, video: Video | None, headline: str | None) -> dict[str, Any]:
    return {
        "id": item.id, "video_id": item.video_id, "stage": item.stage, "status": item.status,
        "attempts": item.attempts, "error": item.error,
        "next_attempt_at": iso_utc(item.next_attempt_at), "updated_at": iso_utc(item.updated_at),
        "priority": item.priority, "bypass_limit": bool(item.bypass_limit),
        "title": (video.title or (video.description or "")[:120]) if video else None,
        "headline": headline,
        "username": video.username if video else None,
        "platform": video.platform if video else None,
        "url": video.url if video else None,
    }


def card_for(session: Session, video_id: str) -> dict[str, Any] | None:
    """The feed card of one video (its distill card, else the triage verdict)."""
    video = session.get(Video, video_id)
    if video is None:
        return None
    cards = {a.kind: a for a in session.scalars(
        select(Analysis).where(Analysis.video_id == video_id, Analysis.kind.in_(("distill", "triage")))
    )}
    card = cards.get("distill") or cards.get("triage")
    return None if card is None else feed.card_json(session, video, card)


# --- app ------------------------------------------------------------------------


class CollectBody(BaseModel):
    channel: str
    platform: str | None = None  # None = detect; bare @name defaults to TikTok
    limit: int = 30


class TranscriptBody(BaseModel):
    force_whisper: bool = False
    refresh: bool = False


class UrlBody(BaseModel):
    url: str


class IdsBody(BaseModel):
    ids: list[str]


class BatchBody(BaseModel):
    ids: list[str]
    action: Literal["transcript", "download"]


class FeedbackBody(BaseModel):
    kind: str


class WatchBody(BaseModel):
    channel: str
    platform: str | None = None
    backlog_n: int = 5


class ProfileBody(BaseModel):
    text: str


def _event_sender(store: Store) -> Any:
    from ..distill.notify import make_event_handler

    return make_event_handler(store)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings)
    _sender: dict[str, Any] = {}

    def events() -> Any:
        """Telegram notifier, built on first use (reads TG_* from the settings)."""
        if "fn" not in _sender:
            _sender["fn"] = _event_sender(store)
        return _sender["fn"]
    jobs = Jobs()
    app = FastAPI(title="tiktokpars", docs_url="/api/docs", redoc_url=None)

    @app.middleware("http")
    async def same_origin_writes(request, call_next):
        """Any web page can POST to 127.0.0.1 from the browser (no CORS preflight for
        body-less requests). Writes are accepted only from this UI itself."""
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            host = urlsplit(origin).hostname if origin and origin != "null" else None
            if site == "cross-site" or (origin and host not in ("127.0.0.1", "localhost")):
                return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        return await call_next(request)
    app.state.store, app.state.jobs = store, jobs

    def get_video(video_id: str) -> Video:
        with store.sessions() as session:
            video = session.get(Video, video_id)
        if video is None:
            raise HTTPException(404, f"video {video_id} not found")
        return video

    def start_transcript(video_id_or_url: str, label: str, body: TranscriptBody) -> Job:
        def run(job: Job) -> dict[str, Any]:
            t = transcribe(
                store, video_id_or_url, force_whisper=body.force_whisper,
                refresh=body.refresh or body.force_whisper,
            )
            return t.to_dict()

        return jobs.submit("transcript", video_id_or_url, label, run)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return INDEX_HTML.read_text(encoding="utf-8")

    @app.get("/api/channels")
    def channels() -> list[dict[str, Any]]:
        with store.sessions() as session:
            counts = dict(
                session.execute(
                    select(Video.platform + ":" + Video.username, func.count()).group_by(
                        Video.platform, Video.username
                    )
                ).all()
            )
            accounts = session.scalars(select(Account).order_by(Account.updated_at.desc())).all()
            return [account_json(a, counts.get(f"{a.platform}:{a.username}", 0)) for a in accounts]

    @app.get("/api/videos")
    def videos(platform: str | None = None, username: str | None = None) -> list[dict[str, Any]]:
        return [video_json(v, settings) for v in list_videos(store, platform, username)]

    @app.post("/api/collect")
    def collect(body: CollectBody) -> dict[str, Any]:
        try:
            channel = parse_channel(body.channel, body.platform or None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        limit = max(0, min(body.limit, 2000))

        def run(job: Job) -> dict[str, Any]:
            results = collect_channel(store, channel, limit=limit)
            ok = [r for r in results if not r.error]
            if not ok:
                raise JobError("; ".join(r.error or "" for r in results))
            return {
                "platform": channel.platform, "username": channel.handle,
                "videos": max(r.videos for r in ok), "new": sum(r.new for r in ok),
                "errors": [f"{r.backend}: {r.error}" for r in results if r.error],
            }

        job = jobs.submit("collect", channel.label, f"Канал {channel.label}", run)
        return job.public() | {"platform": channel.platform, "username": channel.handle}

    @app.post("/api/videos/{video_id}/download")
    def download_one(video_id: str) -> dict[str, Any]:
        video = get_video(video_id)
        job = jobs.submit(
            "download", video_id, f"Скачивание {video.video_id}",
            lambda job: {"path": download(store, video_id)},
        )
        return job.public()

    @app.post("/api/videos/{video_id}/transcript")
    def transcript_start(video_id: str, body: TranscriptBody | None = None) -> dict[str, Any]:
        get_video(video_id)
        return start_transcript(video_id, f"Текст {video_id}", body or TranscriptBody()).public()

    @app.get("/api/videos/{video_id}/transcript")
    def transcript_get(video_id: str) -> dict[str, Any]:
        video = get_video(video_id)
        if not video.transcript_path or not Path(video.transcript_path).exists():
            raise HTTPException(404, "no transcript yet")
        srt = Path(video.transcript_path).with_suffix(".srt")
        return {
            "video_id": video_id,
            "source": video.transcript_source,
            "text": Path(video.transcript_path).read_text(encoding="utf-8"),
            "has_srt": srt.exists(),
        }

    @app.post("/api/transcript-url")
    def transcript_url(body: UrlBody) -> dict[str, Any]:
        ref = parse_video(body.url)
        if ref is None:
            raise HTTPException(400, "нужна ссылка на одно видео TikTok или YouTube")
        return start_transcript(ref.url, f"Текст {ref.platform}:{ref.video_id}", TranscriptBody()).public()

    @app.post("/api/videos/batch")
    def videos_batch(body: BatchBody) -> dict[str, Any]:
        """Transcribe or download many videos as one queued job with progress."""
        ids = list(dict.fromkeys(body.ids))  # dedupe, keep order
        if not ids:
            raise HTTPException(400, "no videos selected")
        if body.action == "transcript":
            work, kind, label = (lambda vid: transcribe(store, vid)), "transcript", "Тексты"
        else:
            work, kind, label = (lambda vid: download(store, vid)), "download", "Скачивание"

        def run(job: Job) -> dict[str, Any]:
            for vid in ids:
                try:
                    work(vid)
                except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
                    job.failed[vid] = f"{type(exc).__name__}: {exc}"
                job.done_ids.append(vid)
            return {"total": len(ids), "failed": len(job.failed)}

        key = f"batch:{body.action}:{','.join(sorted(ids))}"
        return jobs.submit(kind, key, f"{label}: {len(ids)} видео", run, ids=ids).public()

    @app.post("/api/videos/delete")
    def videos_delete(body: IdsBody) -> dict[str, int]:
        return delete_videos(store, body.ids)

    @app.delete("/api/channels/{platform}/{username}")
    def channel_delete(platform: str, username: str) -> dict[str, int]:
        return delete_channel(store, platform, username)

    @app.get("/api/jobs")
    def jobs_recent() -> list[dict[str, Any]]:
        return [j.public() for j in jobs.recent()]

    @app.get("/api/jobs/{job_id}")
    def job_get(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job.public()

    @app.get("/files/thumb/{video_id}")
    def thumb(video_id: str):
        video = get_video(video_id)
        if _inside(video.thumb_path, settings.data_dir):
            return FileResponse(video.thumb_path)
        if video.thumbnail_url:
            return RedirectResponse(video.thumbnail_url)
        raise HTTPException(404)

    @app.get("/files/video/{video_id}")
    def media(video_id: str):
        video = get_video(video_id)
        if not _inside(video.media_path, settings.data_dir):
            raise HTTPException(404, "not downloaded")
        return FileResponse(video.media_path, media_type="video/mp4")

    @app.get("/files/transcript/{video_id}.{ext}")
    def transcript_file(video_id: str, ext: str):
        video = get_video(video_id)
        if ext not in ("txt", "srt") or not video.transcript_path:
            raise HTTPException(404)
        path = Path(video.transcript_path).with_suffix(f".{ext}")
        if not _inside(str(path), settings.data_dir):
            raise HTTPException(404)
        return FileResponse(path, filename=f"{video.platform}-{video_id}.{ext}")

    # --- the «useful video» feed (the pipeline daemon fills it) -------------------

    sessions = store.sessions

    def require_video(session: Session, video_id: str) -> Video:
        video = session.get(Video, video_id)
        if video is None:
            raise HTTPException(404, f"video {video_id} not found")
        return video

    def require_item(item_id: int) -> PipelineItem:
        with sessions() as session:
            item = session.get(PipelineItem, item_id)
        if item is None:
            raise HTTPException(404, f"queue item {item_id} not found")
        return item

    @app.get("/api/feed")
    def feed_get(
        view: Literal["today", "archive"] = "today",
        category: str | None = None,
        q: str | None = None,
        rejected: int = 0,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        today_limit = cfg.get(sessions, "today_limit")
        with sessions() as session:
            if view == "today":
                cards = feed.today(session, limit=today_limit,
                                   min_score=cfg.get(sessions, "today_min_score"))
            else:
                cards = feed.archive(
                    session, category=category or None, q=(q or "").strip() or None,
                    rejected=bool(rejected), limit=max(1, min(limit, 200)), offset=max(0, offset),
                )
        return {"view": view, "cards": cards, "categories": CATEGORY_LABELS}

    @app.get("/api/cards/{video_id}")
    def card_get(video_id: str) -> dict[str, Any]:
        with sessions() as session:
            require_video(session, video_id)
            card = card_for(session, video_id)
        if card is None:
            raise HTTPException(404, f"no card for {video_id} yet")
        return card

    @app.post("/api/cards/{video_id}/feedback")
    def feedback_add(video_id: str, body: FeedbackBody) -> dict[str, Any]:
        if body.kind not in feed.KINDS:
            raise HTTPException(400, f"unknown feedback {body.kind!r}; expected one of {feed.KINDS}")
        try:
            changed = feed.apply_feedback(sessions, video_id, body.kind)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        with sessions() as session:
            return changed | {"card": card_for(session, video_id)}

    @app.delete("/api/cards/{video_id}/feedback/{kind}")
    def feedback_undo(video_id: str, kind: str) -> dict[str, Any]:
        if kind not in UNDO_KINDS:
            raise HTTPException(400, f"only {UNDO_KINDS} can be taken back, not {kind!r}")
        with sessions() as session:
            require_video(session, video_id)
        undone = feed.undo_feedback(sessions, video_id, kind)
        with sessions() as session:
            return {"kind": kind, "undone": undone, "card": card_for(session, video_id)}

    @app.get("/api/queues")
    def queues_get(stage: str | None = None, status: str | None = None, limit: int = 200) -> dict[str, Any]:
        if stage and stage not in queue.STAGES:
            raise HTTPException(400, f"unknown stage {stage!r}")
        if status and status not in queue.STATUSES:
            raise HTTPException(400, f"unknown status {status!r}")
        items = queue.list_items(sessions, stage or None, status or None, max(1, min(limit, 1000)))
        vids = {i.video_id for i in items}
        with sessions() as session:
            videos = {v.video_id: v for v in session.scalars(select(Video).where(Video.video_id.in_(vids)))}
            heads = dict(session.execute(
                select(Analysis.video_id, Analysis.headline)
                .where(Analysis.video_id.in_(vids), Analysis.kind == "distill")
            ).all())
        return {
            "counts": queue.counts(sessions),
            "items": [item_json(i, videos.get(i.video_id), heads.get(i.video_id)) for i in items],
            **worker_json(sessions),
        }

    @app.post("/api/queues/{item_id}/remove")
    def queue_remove(item_id: int) -> dict[str, Any]:
        item = require_item(item_id)
        return {"ok": True, "video_id": item.video_id,
                "removed": queue.remove_video(sessions, item.video_id)}

    @app.post("/api/queues/{item_id}/restore")
    def queue_restore(item_id: int) -> dict[str, Any]:
        require_item(item_id)
        if not queue.restore(sessions, item_id):
            raise HTTPException(409, "элемент не удалён — возвращать нечего")
        return {"ok": True}

    @app.post("/api/queues/{item_id}/retry")
    def queue_retry(item_id: int) -> dict[str, Any]:
        require_item(item_id)
        if not queue.retry(sessions, item_id):
            raise HTTPException(409, "элемент не в ошибке — повторять нечего")
        return {"ok": True}

    def parse_watch(body: WatchBody):
        try:
            return parse_channel(body.channel, body.platform or None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/watched")
    def watched_list() -> list[dict[str, Any]]:
        with sessions() as session:
            rows = session.scalars(select(WatchedChannel).order_by(WatchedChannel.id)).all()
            cards = dict(session.execute(
                select(Video.platform + ":" + Video.username, func.count(func.distinct(Video.video_id)))
                .join(Analysis, Analysis.video_id == Video.video_id)
                .where(Analysis.kind == "distill", Analysis.useful.is_(True))
                .group_by(Video.platform, Video.username)
            ).all())
            queued = dict(session.execute(
                select(Video.platform + ":" + Video.username, func.count())
                .join(PipelineItem, PipelineItem.video_id == Video.video_id)
                .where(PipelineItem.status.in_(("queued", "running")))
                .group_by(Video.platform, Video.username)
            ).all())
            return [{
                "id": w.id, "platform": w.platform, "username": w.username,
                "label": f"{w.platform}:@{w.username}", "added_at": iso_utc(w.added_at),
                "backlog_n": w.backlog_n, "last_discover_at": iso_utc(w.last_discover_at),
                "cards": cards.get(f"{w.platform}:{w.username}", 0),
                "in_queue": queued.get(f"{w.platform}:{w.username}", 0),
            } for w in rows]

    @app.post("/api/watched")
    def watched_add(body: WatchBody) -> dict[str, Any]:
        channel = parse_watch(body)
        with sessions() as session:
            existing = session.scalar(select(WatchedChannel).where(
                WatchedChannel.platform == channel.platform, WatchedChannel.username == channel.handle))
            if existing is None:
                session.add(WatchedChannel(platform=channel.platform, username=channel.handle,
                                           backlog_n=max(0, min(body.backlog_n, 50))))
                session.commit()
        return {"platform": channel.platform, "username": channel.handle,
                "label": channel.label, "added": existing is None}

    @app.delete("/api/watched")
    def watched_remove(body: WatchBody) -> dict[str, Any]:
        channel = parse_watch(body)
        with sessions() as session:
            result = session.execute(delete(WatchedChannel).where(
                WatchedChannel.platform == channel.platform, WatchedChannel.username == channel.handle))
            session.commit()
        return {"platform": channel.platform, "username": channel.handle,
                "removed": bool(result.rowcount)}

    @app.get("/api/pipeline/settings")
    def settings_get() -> dict[str, Any]:
        return {"settings": cfg.get_all(sessions), "defaults": cfg.DEFAULTS}

    @app.put("/api/pipeline/settings")
    def settings_put(body: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(body) - set(cfg.DEFAULTS))
        if unknown:
            raise HTTPException(400, f"unknown settings {unknown}; expected {sorted(cfg.DEFAULTS)}")
        # Validate everything first: one bad value must not leave half of the form saved.
        for key, value in body.items():
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise HTTPException(400, f"{key}: expected a number, got {value!r}")
            try:
                cfg.check(key, cfg._convert(key, value))
            except (TypeError, ValueError, OverflowError) as exc:
                raise HTTPException(400, f"{key}: {exc}") from exc
        for key, value in body.items():
            cfg.set_value(sessions, key, value)
        return settings_get()

    @app.get("/api/profile")
    def profile_get() -> dict[str, str]:
        return {"text": read_profile(settings.data_dir)}

    @app.put("/api/profile")
    def profile_put(body: ProfileBody) -> dict[str, str]:
        if len(body.text) > PROFILE_MAX_CHARS:
            raise HTTPException(400, f"profile is longer than {PROFILE_MAX_CHARS} characters")
        write_profile(settings.data_dir, body.text)
        return {"text": read_profile(settings.data_dir)}

    @app.get("/api/usage")
    def usage_get(days: int = 7) -> dict[str, Any]:
        with sessions() as session:
            return usage_report(session, days=max(1, min(days, 365)))

    @app.get("/api/pipeline/status")
    def pipeline_status() -> dict[str, Any]:
        with sessions() as session:
            quota = quota_json(session)
            watched = session.scalar(select(func.count()).select_from(WatchedChannel))
        return {"counts": queue.counts(sessions), "quota": quota, "watched": watched,
                "burn": burn.status(sessions), **worker_json(sessions)}

    @app.post("/api/burn/start")
    def burn_start() -> dict[str, Any]:
        state = burn.start(sessions)
        events()("burn_started", until=state["until"], cap=state["cap"])
        return state

    @app.post("/api/burn/stop")
    def burn_stop() -> dict[str, Any]:
        was_on = burn.is_active(sessions)
        burn.stop(sessions)
        if was_on:
            events()("burn_done", reason="manual")
        return burn.status(sessions)

    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    p = argparse.ArgumentParser(prog="tiktokpars-web", description="Local web UI for tiktokpars")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1", help="keep 127.0.0.1 unless you know why")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"tiktokpars web UI: http://{args.host}:{args.port}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")
    return 0
