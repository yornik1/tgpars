"""Local web UI: enter a channel, browse its videos, download them, get transcripts.

Binds to 127.0.0.1 only. Long operations (channel listing, downloads, Whisper)
run as background jobs that the page polls, so a request never hangs on them.

    tiktokpars-web            # http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import service
from ..backends.ytdlp_backend import readable_error
from ..config import Settings, load_settings
from ..db.models import (
    Account,
    Analysis,
    LLMCall,
    PipelineItem,
    QuotaSnapshot,
    ScoutCandidate,
    Video,
    WatchedChannel,
    as_utc,
    iso_utc,
    open_video,
)
from ..distill import burn, feed, pipeline, queue, scout, vibe_quota
from ..distill import settings as cfg
from ..distill.llm import agent_cli_path
from ..distill.notify import error_kind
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
from ..targets import Channel, parse_channel, parse_video
from .protos import ProtoError, ProtoServer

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
            # «Разведка»: one candidate at a time (whisper + a Sonnet call each).
            "scout": ThreadPoolExecutor(1, thread_name_prefix="scout"),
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
                job.error = readable_error(exc)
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
UNDO_KINDS = ("up", "down", "star", "done", "todo")
# «+ Добавить канал» estimate when there is no history yet.
DEFAULT_TOKENS_PER_VIDEO = 15_000
DEFAULT_SECONDS_PER_VIDEO = 60
MAX_BACKLOG = pipeline.WHOLE_CHANNEL


def quota_json(session: Session) -> dict[str, Any] | None:
    snap = session.scalars(select(QuotaSnapshot).order_by(QuotaSnapshot.ts.desc()).limit(1)).first()
    if snap is None:
        return None
    return {
        "ts": iso_utc(snap.ts), "five_hour": snap.five_hour, "seven_day": snap.seven_day,
        "five_hour_resets_at": iso_utc(snap.five_hour_resets_at),
        "seven_day_resets_at": iso_utc(snap.seven_day_resets_at),
    }


BOOT_ID = uuid.uuid4().hex[:12]  # changes with every web restart


def vibe_budget_json(sessions: Any) -> dict[str, int]:
    """Vibe tokens spent now (month, last 5 h) and our own budget for them (0 = none)."""
    q = vibe_quota.snapshot(sessions)
    return {k: q[k] for k in ("month_used", "month_budget", "window_used", "window_budget")}


def _lane_why(error: str) -> str:
    """Why a lane waits, named after the backend that refused (the text carries it)."""
    kind, vibe = error_kind(error), "vibe" in (error or "").lower()
    if kind == "billing":
        return ("подписка " + ("Mistral Vibe" if vibe else "Claude")
                + " не работает (не оплачена или закончилась) — нажатое доделается, когда заработает")
    if kind == "rate":
        if error.startswith("vibe ") and "token" in error:
            return "свой бюджет токенов Vibe (настройка vibe_tokens_month)"
        return "лимит Mistral Vibe" if vibe else "лимит подписки Claude"
    if kind == "auth":
        return "vibe не залогинен" if vibe else "claude не залогинен — нужен /login"
    if kind == "network":
        return "нет сети"
    return (error or "")[:160]


_BURN_STOP_WHY = {"cap": "окно заполнено до порога", "limit": "модель упёрлась в лимит",
                  "window": "окно сбросилось", "night": "ночь закончилась", "manual": "остановлено вручную"}
BURN_STOP_SHOWN = timedelta(hours=1)


def _hm(dt: datetime) -> str:
    return dt.astimezone().strftime("%H:%M")


def notices_json(sessions: Any, burn_state: dict[str, Any],
                 now: datetime | None = None) -> list[dict[str, str]]:
    """Service events for the status panel, read from their owners (not sent to Telegram)."""
    now = now or datetime.now(UTC)
    rows = []
    for p in pipeline.lane_pauses(sessions, now):
        why = _lane_why(p["error"])
        rows.append({"kind": f"lane:{p['lane']}",
                     "text": f"⏸ Полоса «{p['lane']}» ждёт до {_hm(p['until'])}: {why}."})
    with sessions() as session:
        limited = session.execute(
            select(PipelineItem.stage, func.count())
            .where(PipelineItem.status == "queued", PipelineItem.error == pipeline.DAILY_LIMIT_REASON,
                   PipelineItem.next_attempt_at > now)
            .group_by(PipelineItem.stage)).all()
    for stage, n in limited:
        rows.append({"kind": f"limit:{stage}",
                     "text": f"⏸ Дневной лимит «{stage}» исчерпан: {n} ждут полуночи."})
    stop = burn_state.get("last_stop")
    if stop and now - datetime.fromisoformat(stop["at"]) < BURN_STOP_SHOWN:
        at = datetime.fromisoformat(stop["at"])
        why = _BURN_STOP_WHY.get(stop["reason"], stop["reason"] or "")
        rows.append({"kind": "burn", "text": f"🧯 «Жечь» выключен в {_hm(at)}: {why}."})
    return rows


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


def _key(platform: str, username: str) -> str:
    return f"{platform}:{username}"


def unprocessed_query(wc: WatchedChannel):
    """Listed videos of a channel that never entered the pipeline (as in burn)."""
    return select(Video.video_id).where(
        Video.platform == wc.platform, Video.username == wc.username,
        Video.video_id.not_in(select(PipelineItem.video_id)))


def channel_progress(session: Session) -> list[dict[str, Any]]:
    """Per watched channel: listed videos, processed (text done or skipped), cards,
    best score, videos waiting in the queues."""
    rows = session.scalars(select(WatchedChannel).order_by(WatchedChannel.id)).all()
    chan = Video.platform + ":" + Video.username

    def grouped(query) -> dict[str, Any]:
        return dict(session.execute(query.group_by(Video.platform, Video.username)).all())

    listed = grouped(select(chan, func.count()).where(open_video()))
    processed = grouped(
        select(chan, func.count(func.distinct(Video.video_id)))
        .join(PipelineItem, PipelineItem.video_id == Video.video_id)
        .where(PipelineItem.stage == "transcribe", PipelineItem.status.in_(("done", "skipped"))))
    cards = grouped(
        select(chan, func.count(func.distinct(Video.video_id)))
        .join(Analysis, Analysis.video_id == Video.video_id)
        .where(Analysis.kind == "distill", Analysis.useful.is_(True)))
    best = grouped(
        select(chan, func.max(Analysis.score))
        .join(Analysis, Analysis.video_id == Video.video_id)
        .where(Analysis.kind == "distill", Analysis.useful.is_(True)))
    waiting = grouped(
        select(chan, func.count(func.distinct(Video.video_id)))
        .join(PipelineItem, PipelineItem.video_id == Video.video_id)
        .where(PipelineItem.status.in_(("queued", "running"))))
    unprocessed = grouped(
        select(chan, func.count()).where(Video.video_id.not_in(select(PipelineItem.video_id)),
                                         open_video()))
    out = []
    for w in rows:
        k = _key(w.platform, w.username)
        out.append({
            "id": w.id, "platform": w.platform, "username": w.username,
            "label": f"{w.platform}:@{w.username}", "added_at": iso_utc(w.added_at),
            "backlog_n": w.backlog_n, "last_discover_at": iso_utc(w.last_discover_at),
            "listed": listed.get(k, 0), "processed": processed.get(k, 0),
            "cards": cards.get(k, 0), "best_score": best.get(k),
            "waiting": waiting.get(k, 0), "in_queue": waiting.get(k, 0),
            "unprocessed": unprocessed.get(k, 0),
        })
    return out


def running_json(session: Session) -> list[dict[str, Any]]:
    """What the worker is doing right now: stage + the video's headline or title."""
    rows = session.execute(
        select(PipelineItem, Video)
        .outerjoin(Video, Video.video_id == PipelineItem.video_id)
        .where(PipelineItem.status == "running")
        .order_by(PipelineItem.updated_at.desc())
    ).all()
    heads = dict(session.execute(
        select(Analysis.video_id, Analysis.headline).where(
            Analysis.video_id.in_([i.video_id for i, _ in rows]), Analysis.kind == "distill")
    ).all()) if rows else {}
    return [{
        "stage": i.stage, "video_id": i.video_id, "headline": heads.get(i.video_id),
        "title": (v.title or (v.description or "")[:120]) if v else None,
        "platform": v.platform if v else None, "username": v.username if v else None,
    } for i, v in rows]


def estimate_json(session: Session, n: int) -> dict[str, Any]:
    """Average tokens and seconds per video from history (defaults without history)."""
    tokens = (LLMCall.input_tokens + LLMCall.output_tokens + LLMCall.cache_create
              + LLMCall.cache_read)
    total, videos, llm_ms = session.execute(
        select(func.sum(tokens), func.count(func.distinct(LLMCall.video_id)),
               func.sum(LLMCall.duration_ms))
        .where(LLMCall.stage.in_(("triage", "distill")), LLMCall.video_id.is_not(None))
    ).one()
    from_history = bool(videos)
    per_video = round(total / videos) if videos else DEFAULT_TOKENS_PER_VIDEO
    # Text lane throughput: gaps between consecutive finished transcriptions (a gap
    # over 15 min is idle time, not work). The model lane runs in parallel.
    done = [as_utc(t) for t in session.scalars(
        select(PipelineItem.updated_at)
        .where(PipelineItem.stage == "transcribe", PipelineItem.status.in_(("done", "skipped")))
        .order_by(PipelineItem.updated_at.desc()).limit(200))]
    gaps = sorted(g for a, b in pairwise(done)
                  if 0 < (g := (a - b).total_seconds()) <= 900)
    text_s = gaps[len(gaps) // 2] if gaps else None
    llm_s = (llm_ms or 0) / 1000 / videos if videos else None
    known = [x for x in (text_s, llm_s) if x]
    seconds = round(max(known)) if known else DEFAULT_SECONDS_PER_VIDEO
    return {
        "n": n, "from_history": from_history,
        "tokens_per_video": per_video, "seconds_per_video": seconds,
        "tokens": per_video * n, "minutes": round(seconds * n / 60) if n else None,
    }


# --- app ------------------------------------------------------------------------


class CollectBody(BaseModel):
    channel: str
    platform: str | None = None  # None = detect; bare @name defaults to TikTok
    limit: int = 30


class TranscriptBody(BaseModel):
    force_whisper: bool = False
    refresh: bool = False


class BurnBody(BaseModel):
    steps: list[str] | None = None  # subset of burn.ALL_STEPS; empty/None = all


class UrlBody(BaseModel):
    url: str


class IdsBody(BaseModel):
    ids: list[str]


class BatchBody(BaseModel):
    ids: list[str]
    action: Literal["transcript", "download"]


class FeedbackBody(BaseModel):
    kind: str


class ScoutFindBody(BaseModel):
    topics: list[str] = []
    limit: int = scout.FIND_LIMIT


class ScoutAddBody(BaseModel):
    channels: str  # @names / links, separated by spaces, commas or new lines


class WatchBody(BaseModel):
    channel: str
    platform: str | None = None
    backlog_n: int = 5  # 0 = the whole channel


class MoreBody(BaseModel):
    n: int = 30


class ProfileBody(BaseModel):
    text: str


def _event_sender(store: Store) -> Any:
    from ..distill.notify import make_event_handler

    return make_event_handler(store)


class ProtoRevealBody(BaseModel):
    where: Literal["folder", "terminal"] = "folder"


TERMINAL_APPS = ("/Applications/iTerm.app", "/Applications/Ghostty.app", "/Applications/Warp.app")


def terminal_app() -> str:
    """The person's terminal: iTerm (or another installed one), else Terminal."""
    return next((a for a in TERMINAL_APPS if Path(a).exists()), "Terminal")


class ProtoHideBody(BaseModel):
    slugs: list[str]
    hidden: bool = True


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
    protos = ProtoServer(Path(settings.prototypes_dir), store.sessions)
    # Prototypes run in this process and call the logged-in claude/vibe by name.
    os.environ["PATH"] = agent_cli_path(settings)
    os.environ["VIBE_SESSION_LOGGING__ENABLED"] = "false"

    # --- «Прототипы»: listed here, opened on this same port under /p/<slug>/ ----------

    @app.get("/api/protos")
    def protos_list() -> dict[str, Any]:
        with store.sessions() as session:
            return {"items": protos.listing(session)}

    @app.post("/api/protos/{slug}/reveal")
    def proto_reveal(slug: str, body: ProtoRevealBody) -> dict[str, Any]:
        """«📂 Папка» / «⌨️ Терминал»: open the prototype's folder in Finder or in a terminal
        window there (this is the person's own Mac; no shell is exposed to the page)."""
        folder = protos.folders().get(slug)
        if folder is None:
            raise HTTPException(404, f"прототипа {slug} нет")
        cmd = ["open", str(folder)] if body.where == "folder" else ["open", "-a", terminal_app(), str(folder)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if res.returncode != 0:
            raise HTTPException(500, f"не открылось: {res.stderr.strip() or res.returncode}")
        return {"opened": body.where, "folder": str(folder)}

    @app.post("/api/protos/hide")
    def protos_hide(body: ProtoHideBody) -> dict[str, Any]:
        """«Скрыть» / «Вернуть» (one or many, e.g. «скрыть все демо»): the folders stay."""
        return {"changed": protos.set_hidden(body.slugs, body.hidden)}

    @app.post("/api/protos/{slug}/recheck")
    def proto_recheck(slug: str) -> dict[str, Any]:
        """«↻ Проверить заново»: the prototype's check.py again and a fresh report."""
        item = next((i for i in protos_list()["items"] if i["slug"] == slug), None)
        if item is None or not item["video_id"]:
            raise HTTPException(404, f"прототипа {slug} нет")

        def run(job: Job) -> dict[str, Any]:
            report = pipeline.recheck_poc(store, item["video_id"])
            if not report:
                raise JobError("проверка прошла, но отчёт не написался — попробуйте ещё раз")
            return report

        return jobs.submit("collect", f"proto-{slug}", f"Прототип: проверяю «{item['title']}»", run).public()

    @app.get("/p/{slug}")
    def proto_root(slug: str) -> RedirectResponse:
        return RedirectResponse(f"/p/{slug}/")

    @app.api_route("/p/{slug}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
    async def proto_any(slug: str, path: str, request: Request) -> Response:
        body = await request.body()
        target = "/" + path + (f"?{request.url.query}" if request.url.query else "")
        try:
            status, headers, out = await run_in_threadpool(
                protos.serve, slug, request.method, target, dict(request.headers), body)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ProtoError as exc:
            return Response(str(exc), status_code=500, media_type="text/plain; charset=utf-8")
        resp = Response(out, status_code=status)
        for k, v in headers:
            resp.headers.append(k, v)
        return resp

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
    def index() -> HTMLResponse:
        # no-store + «boot» in /api/overview: an open tab reloads itself after a restart,
        # so it never keeps running the old page against the new server.
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store"})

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
        """Videos of a channel, each with its pipeline stages and card (for «Каналы»)."""
        rows = [video_json(v, settings) for v in list_videos(store, platform, username)]
        ids = [r["video_id"] for r in rows]
        if not ids:
            return rows
        stages: dict[str, dict[str, Any]] = {}
        cards: dict[str, dict[str, Any]] = {}
        with sessions() as session:
            for item in session.scalars(select(PipelineItem).where(PipelineItem.video_id.in_(ids))):
                stages.setdefault(item.video_id, {})[item.stage] = {
                    "id": item.id, "status": item.status, "error": item.error}
            slugs: dict[str, str] = {}
            for a in session.scalars(select(Analysis).where(
                    Analysis.video_id.in_(ids), Analysis.kind.in_(("triage", "distill", "poc")))):
                if a.kind == "poc":
                    slugs[a.video_id] = json.loads(a.json or "{}").get("slug")
                    continue
                # The distill card wins over the triage verdict.
                if a.kind == "distill" or a.video_id not in cards:
                    cards[a.video_id] = {"kind": a.kind, "useful": a.useful, "score": a.score,
                                         "headline": a.headline}
        for r in rows:
            r["pipeline"] = stages.get(r["video_id"], {})
            r["card"] = cards.get(r["video_id"])
            r["poc_slug"] = slugs.get(r["video_id"])
        return rows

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
        view: Literal["feed", "today", "archive", "todo", "done"] = "feed",
        category: str | None = None,
        q: str | None = None,
        rejected: int = 0,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """``feed`` («Входящие»): {"ready", "new", "best", "weak", "counts"};
        ``todo`` («Сделать»), ``done`` («Архив»), ``archive`` (search / «Отсеяно»): {"cards"}."""
        with sessions() as session:
            if view in ("feed", "today"):
                data = feed.main_feed(
                    session, limit=cfg.get(sessions, "today_limit"),
                    min_score=cfg.get(sessions, "today_min_score"), category=category or None)
                return {"view": "feed", **data, "categories": CATEGORY_LABELS}
            if view == "todo":
                cards = feed.todo_list(session, category=category or None)
            else:
                cards = feed.archive(
                    session, category=category or None, q=(q or "").strip() or None,
                    rejected=bool(rejected), done=view == "done",
                    limit=max(1, min(limit, 200)), offset=max(0, offset),
                )
            counts = feed.counts(session)
        return {"view": view, "cards": cards, "counts": counts, "categories": CATEGORY_LABELS}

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
        items = queue.list_items(sessions, stage or None, status or None, max(1, min(limit, 5000)))
        vids = {i.video_id for i in items}
        with sessions() as session:
            videos = {v.video_id: v for v in session.scalars(select(Video).where(Video.video_id.in_(vids)))}
            heads = dict(session.execute(
                select(Analysis.video_id, Analysis.headline)
                .where(Analysis.video_id.in_(vids), Analysis.kind == "distill")
            ).all())
            slugs = {a.video_id: json.loads(a.json or "{}").get("slug") for a in session.scalars(
                select(Analysis).where(Analysis.video_id.in_(vids), Analysis.kind == "poc"))}
        return {
            "counts": queue.counts(sessions),
            "items": [{**item_json(i, videos.get(i.video_id), heads.get(i.video_id)),
                       "poc_slug": slugs.get(i.video_id)} for i in items],
            **worker_json(sessions),
        }

    @app.post("/api/queues/{item_id}/remove")
    def queue_remove(item_id: int) -> dict[str, Any]:
        item = require_item(item_id)
        return {"ok": True, "video_id": item.video_id,
                "removed": queue.remove_video(sessions, item.video_id)}

    @app.post("/api/queues/remove-videos")
    def queue_remove_videos(body: IdsBody) -> dict[str, Any]:
        """🗑 for several videos at once: every stage of each -> removed."""
        ids = list(dict.fromkeys(body.ids))[:5000]
        removed = {vid: queue.remove_video(sessions, vid) for vid in ids}
        return {"videos": sum(1 for n in removed.values() if n), "removed": sum(removed.values())}

    @app.post("/api/queues/enqueue")
    def queue_enqueue(body: IdsBody) -> dict[str, Any]:
        """«Разобрать» chosen videos (any channel, also not in the feed): ahead of the backlog."""
        ids = list(dict.fromkeys(body.ids))[:500]
        with sessions() as session:
            known = set(session.scalars(select(Video.video_id).where(Video.video_id.in_(ids))))
        missing = [v for v in ids if v not in known]
        if missing:
            raise HTTPException(404, f"unknown videos: {', '.join(missing[:5])}")
        return {"queued": sum(queue.enqueue(sessions, vid, "transcribe") for vid in ids)}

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
            return channel_progress(session)

    @app.get("/api/watched/estimate")
    def watched_estimate(n: int = 30) -> dict[str, Any]:
        with sessions() as session:
            return estimate_json(session, max(0, min(n, MAX_BACKLOG)))

    def set_last_discover(wc_id: int, value: datetime | None) -> None:
        with sessions() as session:
            wc = session.get(WatchedChannel, wc_id)
            if wc is not None:
                wc.last_discover_at = value
                session.commit()

    def first_listing(wc_id: int, channel: Channel, limit: int) -> Job:
        """Background job for a newly added channel: list it, queue its backlog.

        While it runs, a marker keeps the daemon from a parallel first listing. The
        channel counts as discovered only once the backlog is queued: if the job fails
        or dies (or the server restarts), ``last_discover_at`` stays empty and the
        daemon does the first listing with the backlog itself (the marker expires)."""
        mark = pipeline.FIRST_LISTING_MARK.format(wc_id)
        cfg.set_time(sessions, mark)

        def run(job: Job) -> dict[str, Any]:
            try:
                results = service.collect_channel(store, channel, limit=limit)
                if results and all(r.error for r in results):
                    raise JobError("; ".join(r.error or "" for r in results))
                queued = pipeline.queue_new_videos(store, wc_id, backlog=True)
                set_last_discover(wc_id, datetime.now(UTC))
            except BaseException:
                set_last_discover(wc_id, None)
                raise
            finally:
                cfg.set_time(sessions, mark, datetime(1970, 1, 1, tzinfo=UTC))
            listed = max((r.videos for r in results if not r.error), default=0)
            return {"platform": channel.platform, "username": channel.handle,
                    "listed": listed, "queued": queued}

        return jobs.submit("collect", f"watch:{channel.label}",
                           f"Канал {channel.label}: список видео", run)

    def more_job(wc_id: int, channel: Channel, limit: int | None, n: int) -> Job:
        """Background job for «Разобрать ещё N»: list deeper only when ``limit`` is
        given, then queue the next ``n`` unprocessed videos."""

        def run(job: Job) -> dict[str, Any]:
            results = service.collect_channel(store, channel, limit=limit) if limit else []
            failed = bool(results) and all(r.error for r in results)
            queued = pipeline.queue_more(store, wc_id, n)
            if failed and not queued:
                raise JobError("; ".join(r.error or "" for r in results))
            listed = max((r.videos for r in results if not r.error), default=0)
            return {"platform": channel.platform, "username": channel.handle,
                    "listed": listed, "queued": queued}

        # Its own key: a running first listing must not swallow this request.
        return jobs.submit("collect", f"watch-more:{channel.label}",
                           f"Канал {channel.label}: ещё {n}", run)

    @app.post("/api/watched")
    def watched_add(body: WatchBody) -> dict[str, Any]:
        channel = parse_watch(body)
        n = max(0, min(body.backlog_n, MAX_BACKLOG))
        with sessions() as session:
            existing = session.scalar(select(WatchedChannel).where(
                WatchedChannel.platform == channel.platform, WatchedChannel.username == channel.handle))
            if existing is None:
                wc = WatchedChannel(platform=channel.platform, username=channel.handle,
                                    backlog_n=n or MAX_BACKLOG)
                session.add(wc)
                session.commit()
                wc_id = wc.id
        out = {"platform": channel.platform, "username": channel.handle,
               "label": channel.label, "added": existing is None}
        if existing is None:
            with sessions() as session:
                listed = session.scalar(select(func.count()).select_from(Video).where(
                    Video.platform == channel.platform, Video.username == channel.handle)) or 0
            if n and listed >= n:
                # A channel the parser already listed deep enough: no new TikTok listing
                # (each one risks a ban), just queue its latest n videos.
                set_last_discover(wc_id, datetime.now(UTC))
                out["queued"] = pipeline.queue_more(store, wc_id, n)
                out["listed"] = listed
            else:
                out["job"] = first_listing(wc_id, channel, n).public()
        return out

    @app.post("/api/watched/{wc_id}/more")
    def watched_more(wc_id: int, body: MoreBody | None = None) -> dict[str, Any]:
        n = max(1, min((body or MoreBody()).n, MAX_BACKLOG))
        with sessions() as session:
            wc = session.get(WatchedChannel, wc_id)
            if wc is None:
                raise HTTPException(404, f"channel {wc_id} is not in the feed")
            channel = Channel(wc.platform, wc.username)
            listed = session.scalar(select(func.count()).select_from(Video).where(
                Video.platform == wc.platform, Video.username == wc.username)) or 0
            unprocessed = session.scalar(
                select(func.count()).select_from(unprocessed_query(wc).subquery())) or 0
        # List (deeper) only when the already-listed videos do not cover the request
        # and the listing can still grow: every listing of TikTok risks a ban.
        limit = min(listed + n, MAX_BACKLOG) if unprocessed < n and listed < MAX_BACKLOG else None
        job = more_job(wc_id, channel, limit, n)
        return {"id": wc_id, "n": n, "limit": limit, "job": job.public()}

    @app.post("/api/watched/queue-all")
    def watched_queue_all() -> dict[str, Any]:
        """«Разобрать все»: queue every listed, never-processed video of the feed's channels."""
        with sessions() as session:
            ids = list(session.scalars(select(WatchedChannel.id)))
        return {"queued": sum(pipeline.queue_more(store, i, MAX_BACKLOG) for i in ids)}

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

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        """Everything the two status lines of «Лента» need, in one request."""
        burn_state = burn.status(sessions)
        with sessions() as session:
            quota = quota_json(session)
            channels = channel_progress(session)
            n_accounts = session.scalar(select(func.count()).select_from(Account)) or 0
            running = running_json(session)
        notices = notices_json(sessions, burn_state)
        counts = queue.counts(sessions)
        waiting = sum(row.get("queued", 0) for row in counts.values())
        errors = sum(row.get("error", 0) for row in counts.values())
        last = cfg.get_time(sessions, cfg.LAST_DISCOVER_AT)
        return {
            **worker_json(sessions), "quota": quota, "burn": burn_state, "boot": BOOT_ID,
            "llm_backend": store.settings.llm_backend,
            "vibe_budget": (vibe_budget_json(sessions)
                            if store.settings.llm_backend == "vibe" else None),
            "channels": channels, "running": running, "waiting": waiting, "errors": errors,
            "n_accounts": n_accounts,  # rows on the «Каналы» tab, for its counter
            "unprocessed": sum(c["unprocessed"] for c in channels),
            "last_discover_at": iso_utc(last),
            "discover_every_min": cfg.get(sessions, "discover_every_min"),
            "notices": notices,
        }

    @app.get("/api/burn/plan")
    def burn_plan() -> dict[str, Any]:
        return burn.plan(sessions)

    @app.post("/api/burn/start")
    def burn_start(body: BurnBody | None = None) -> dict[str, Any]:
        try:
            state = burn.start(sessions, chosen=body.steps if body else None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        events()("burn_started", until=state["until"], cap=state["cap"])
        return state

    @app.post("/api/burn/stop")
    def burn_stop() -> dict[str, Any]:
        was_on = burn.is_active(sessions)
        burn.stop(sessions)
        if was_on:
            events()("burn_done", reason="manual")
        return burn.status(sessions)

    # --- «Разведка» ------------------------------------------------------------------

    scout.recover_running(store)

    def scout_job() -> Job | None:
        """One background job evaluates every queued candidate (it re-reads the queue)."""
        if scout.next_queued(store) is None:
            return None

        def run(job: Job) -> dict[str, int]:
            def progress(msg: str) -> None:
                job.label = f"Разведка: {msg}"
            return scout.run_queue(store, progress=progress)

        return jobs.submit("scout", "scout-run", "Разведка: оценка каналов", run)

    def scout_state() -> dict[str, Any]:
        with sessions() as session:
            items = scout.listing(session)
            base = scout.baseline(session)
        running = any(j.kind == "scout" and j.status == "running" for j in jobs.recent())
        if not running and any(c["status"] == "queued" for c in items):
            running = scout_job() is not None  # a queue left without a worker
        return {"candidates": items, "baseline": base, "running": running}

    @app.get("/api/scout")
    def scout_get() -> dict[str, Any]:
        return scout_state()

    @app.get("/api/scout/topics")
    def scout_topics() -> dict[str, Any]:
        with sessions() as session:
            return {"topics": scout.default_topics(session)}

    @app.post("/api/scout/find")
    def scout_find(body: ScoutFindBody) -> dict[str, Any]:
        limit = max(1, min(body.limit, 20))

        def run(job: Job) -> dict[str, Any]:
            result = scout.find(store, topics=body.topics, limit=limit)
            if not result["added"]:
                raise JobError("поиск не нашёл новых каналов: попробуйте другие темы")
            scout_job()
            return result

        return jobs.submit("collect", "scout-find", "Разведка: поиск каналов", run).public()

    @app.post("/api/scout/add")
    def scout_add(body: ScoutAddBody) -> dict[str, Any]:
        values = [v for v in body.channels.replace(",", " ").split() if v.strip()]
        if not values:
            raise HTTPException(400, "введите @имя или ссылку на канал")
        result = scout.add(store, values)
        if not result["added"] and result["bad"]:
            raise HTTPException(400, "не похоже на канал: " + ", ".join(result["bad"]))
        job = scout_job()
        return {**result, "job": job.public() if job else None}

    @app.post("/api/scout/{cand_id}/eval")
    def scout_eval(cand_id: int) -> dict[str, Any]:
        if not scout.queue(store, cand_id):
            raise HTTPException(409, "канал уже оценивается или в ленте")
        job = scout_job()
        return {"id": cand_id, "job": job.public() if job else None}

    @app.post("/api/scout/{cand_id}/hide")
    def scout_hide(cand_id: int) -> dict[str, Any]:
        row = scout.set_status(store, cand_id, "hidden")
        if row is None:
            raise HTTPException(404, "кандидат не найден")
        return {"id": cand_id, "status": "hidden"}

    @app.post("/api/scout/{cand_id}/watch")
    def scout_watch(cand_id: int) -> dict[str, Any]:
        with sessions() as session:
            row = session.get(ScoutCandidate, cand_id)
            if row is None:
                raise HTTPException(404, "кандидат не найден")
            body = WatchBody(channel=row.username, platform=row.platform)
        out = watched_add(body)
        scout.set_status(store, cand_id, "watched")
        return out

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
