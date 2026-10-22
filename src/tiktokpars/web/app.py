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
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from ..config import Settings, load_settings
from ..db.models import Account, Video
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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings)
    jobs = Jobs()
    app = FastAPI(title="tiktokpars", docs_url="/api/docs", redoc_url=None)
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
