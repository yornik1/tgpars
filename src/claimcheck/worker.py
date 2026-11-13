"""Job queue worker: one job at a time, list / plan / extract / rank / check."""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from . import jobs, llm
from .check import CheckFailed, check_claim
from .extract import extract_video
from .models import JOB_KINDS, Channel, Claim, Job, LLMCall, Setting, Video, make_sessions
from .plan import plan_channel
from .rank import rank_video
from .sources import list_channel

log = logging.getLogger("claimcheck.worker")
SYSTEM_ERROR_PAUSE = 60.0
# Short interactive work first; extract is the long one.
PICK_ORDER = {"list": 0, "plan": 1, "rank": 2, "check": 3, "extract": 4}
# role whose past calls give the average for a job kind, and the fallback (seconds, tokens)
ESTIMATE_ROLE = {"extract": ("reader",), "check": ("checker", "judge"),
                 "rank": ("planner",), "plan": ("planner",)}
ESTIMATE_FALLBACK = {"extract": (35, 14_000), "check": (60, 15_000),
                     "rank": (40, 12_000), "plan": (40, 12_000)}
CHUNK_SECONDS = 600


def _now() -> datetime:
    return datetime.now(UTC)


def _average_call(sessions: sessionmaker, kind: str) -> tuple[float, float]:
    """(seconds, tokens) of one model call for this job kind: history if any, else the fallback."""
    with sessions() as session:
        row = session.execute(
            select(func.count(), func.avg(LLMCall.duration_ms),
                   func.avg(LLMCall.tokens_in + LLMCall.tokens_out))
            .where(LLMCall.role.in_(ESTIMATE_ROLE[kind]), LLMCall.ok.is_(True))).one()
    n, ms, tokens = row
    if not n or not ms:
        return ESTIMATE_FALLBACK[kind]
    return ms / 1000, float(tokens or 0)


def estimate(sessions: sessionmaker, kind: str, target: str) -> tuple[int | None, int | None]:
    """(est_seconds, est_tokens) for a job, from the average past call of its role."""
    if kind not in ESTIMATE_ROLE:
        return None, None
    seconds, tokens = _average_call(sessions, kind)
    calls = 1
    if kind == "extract":
        with sessions() as session:
            video = session.get(Video, target)
            if video is not None:
                calls = video.chunks_total or math.ceil((video.duration or CHUNK_SECONDS) / CHUNK_SECONDS)
        calls = max(calls, 1)
    return int(seconds * calls), int(tokens * calls)


def enqueue(sessions: sessionmaker, kind: str, target: str) -> Job:
    """Queue a job; refuses a duplicate queued/running job for the same kind and target."""
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    target = str(target)
    with sessions() as session:
        dup = session.scalar(select(Job).where(
            Job.kind == kind, Job.target == target, Job.status.in_(("queued", "running"))))
        if dup is not None:
            raise ValueError(f"{kind} {target} is already {dup.status} (job {dup.id})")
        if kind == "extract":
            video = session.get(Video, target)
            if video is None:
                raise ValueError(f"unknown video {target}")
            video.extract_status = "queued"
        elif kind == "rank":
            video = session.get(Video, target)
            if video is None:
                raise ValueError(f"unknown video {target}")
            video.rank_status = "queued"
        elif kind == "plan":
            if session.get(Channel, target) is None:
                raise ValueError(f"unknown channel {target}")
        elif kind == "check":
            claim = session.get(Claim, int(target))
            if claim is None:
                raise ValueError(f"unknown claim {target}")
            if claim.origin == "news" or not claim.checkable:
                raise ValueError(f"claim {target} is not checkable (news or opinion)")
            claim.status = "queued"
        est_seconds, est_tokens = estimate(sessions, kind, target)
        job = Job(kind=kind, target=target, status="queued",
                  est_seconds=est_seconds, est_tokens=est_tokens)
        session.add(job)
        session.commit()
        return job


def _restore_target(sessions: sessionmaker, kind: str, target: str) -> None:
    """Put the flag of a job's target back after cancel."""
    with sessions() as session:
        if kind == "extract":
            video = session.get(Video, target)
            if video is not None:
                has = session.scalar(select(func.count()).select_from(Claim)
                                     .where(Claim.video_id == target)) or 0
                video.extract_status = "done" if has else "none"
        elif kind == "check":
            claim = session.get(Claim, int(target))
            if claim is not None and claim.status in ("queued", "checking"):
                claim.status = "unchecked"
        elif kind == "rank":
            video = session.get(Video, target)
            if video is not None:
                video.rank_status = "none"
        session.commit()


def _finish(sessions: sessionmaker, job_id: int, status: str, error: str | None = None) -> None:
    with sessions() as session:
        job = session.get(Job, job_id)
        job.status, job.error = status, error[:1000] if error else None
        job.finished_at = _now()
        session.commit()


def _cancel(sessions: sessionmaker, job_id: int, kind: str, target: str) -> None:
    _restore_target(sessions, kind, target)
    _finish(sessions, job_id, "canceled")


def cancel_job(sessions: sessionmaker, job_id: int) -> str:
    """Cancel a job: a queued one at once, a running one at the next chunk/call boundary."""
    with sessions() as session:
        job = session.get(Job, job_id)
        if job is None:
            raise ValueError(f"unknown job {job_id}")
        if job.status not in ("queued", "running"):
            raise ValueError(f"job {job_id} is already {job.status}")
        job.cancel_requested = True
        session.commit()
        status, kind, target = job.status, job.kind, job.target
    if status == "queued":
        _cancel(sessions, job_id, kind, target)
        return "canceled"
    return "cancel requested"


def is_paused(sessions: sessionmaker) -> bool:
    with sessions() as session:
        row = session.get(Setting, "paused")
        return row is not None and row.value == "1"


def set_paused(sessions: sessionmaker, paused: bool) -> None:
    with sessions() as session:
        row = session.get(Setting, "paused")
        if row is None:
            session.add(Setting(key="paused", value="1" if paused else "0"))
        else:
            row.value = "1" if paused else "0"
        session.commit()


def _after_job(sessions: sessionmaker, kind: str, target: str, channel_id: str | None) -> None:
    """Chain the funnel: list -> plan, extract (with own takes) -> rank."""
    try:
        if kind == "list" and channel_id:
            enqueue(sessions, "plan", channel_id)
        elif kind == "extract":
            with sessions() as session:
                own = session.scalar(select(func.count()).select_from(Claim).where(
                    Claim.video_id == target, Claim.origin == "own")) or 0
            if own:
                enqueue(sessions, "rank", target)
    except ValueError as exc:  # already queued
        log.info("follow-up job skipped: %s", exc)


def run_once(
    sessions: sessionmaker | None = None,
    *,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Run the next queued job. Returns False when there is nothing to run (or it is paused)."""
    sessions = sessions or make_sessions()
    with sessions() as session:  # canceled while waiting: finish without running (even when paused)
        for job in list(session.scalars(select(Job).where(
                Job.status == "queued", Job.cancel_requested.is_(True)))):
            queued = (job.id, job.kind, job.target)
            session.expunge(job)
            _cancel(sessions, *queued)
    if is_paused(sessions):
        return False
    with sessions() as session:
        queued = list(session.scalars(select(Job).where(Job.status == "queued")))
        if not queued:
            return False
        job = min(queued, key=lambda j: (PICK_ORDER.get(j.kind, 9), j.id))
        job.status = "running"
        job.started_at = _now()
        session.commit()
        job_id, kind, target = job.id, job.kind, job.target
    log.info("job %d: %s %s", job_id, kind, target)
    pause = False
    channel_id: str | None = None
    try:
        if kind == "list":
            channel = list_channel(
                sessions, target, progress=lambda text: jobs.set_progress(sessions, job_id, text))
            channel_id = channel.id
        elif kind == "plan":
            stats = plan_channel(sessions, target, job_id=job_id, adapters=adapters, config=config)
            if stats.error:
                pause = stats.system_error
                raise RuntimeError(stats.error)
        elif kind == "extract":
            stats = extract_video(sessions, target, job_id=job_id, adapters=adapters,
                                  config=config)
            if stats.error:
                pause = stats.system_error
                raise RuntimeError(stats.error)
            if stats.canceled:
                _cancel(sessions, job_id, kind, target)
                return True
        elif kind == "rank":
            stats = rank_video(sessions, target, job_id=job_id, adapters=adapters, config=config)
            if stats.error:
                pause = stats.system_error
                raise RuntimeError(stats.error)
        elif kind == "check":
            check_claim(sessions, int(target), job_id=job_id, adapters=adapters, config=config)
        else:
            raise ValueError(f"unknown job kind {kind!r}")
        _finish(sessions, job_id, "done")
        _after_job(sessions, kind, target, channel_id)
    except CheckFailed as exc:
        pause = exc.system_error
        _restore_target(sessions, "check", target)
        _finish(sessions, job_id, "failed", str(exc))
    except Exception as exc:
        log.exception("job %d failed", job_id)
        _finish(sessions, job_id, "failed", f"{type(exc).__name__}: {exc}")
        if kind in ("extract", "rank"):
            field_ = "extract_status" if kind == "extract" else "rank_status"
            with sessions() as session:
                video = session.get(Video, target)
                if video is not None and getattr(video, field_) in ("queued", "running"):
                    setattr(video, field_, "failed")
                    if kind == "extract":
                        video.extract_error = str(exc)[:500]
                    session.commit()
    if pause:
        log.warning("system error: pausing %.0f s", SYSTEM_ERROR_PAUSE)
        time.sleep(SYSTEM_ERROR_PAUSE)
    return True


def requeue_running(sessions: sessionmaker) -> int:
    """Jobs left ``running`` by a crashed worker go back to the queue."""
    with sessions() as session:
        jobs_ = list(session.scalars(select(Job).where(Job.status == "running")))
        for job in jobs_:
            job.status = "queued"
        session.commit()
        return len(jobs_)


def run_forever(sessions: sessionmaker | None = None, poll: float = 2.0) -> None:
    sessions = sessions or make_sessions()
    n = requeue_running(sessions)
    if n:
        log.info("%d running job(s) back to the queue", n)
    while True:
        if not run_once(sessions):
            time.sleep(poll)
