"""Job queue worker: one job at a time, list / extract / check."""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from . import llm
from .check import CheckFailed, check_claim
from .extract import extract_video
from .models import JOB_KINDS, Claim, Job, Video, make_sessions
from .sources import list_channel

log = logging.getLogger("claimcheck.worker")
SYSTEM_ERROR_PAUSE = 60.0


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
        job = Job(kind=kind, target=target, status="queued")
        session.add(job)
        if kind == "extract":
            video = session.get(Video, target)
            if video is None:
                raise ValueError(f"unknown video {target}")
            video.extract_status = "queued"
        elif kind == "check":
            claim = session.get(Claim, int(target))
            if claim is None:
                raise ValueError(f"unknown claim {target}")
            claim.status = "queued"
        session.commit()
        return job


def _finish(sessions: sessionmaker, job_id: int, status: str, error: str | None = None) -> None:
    with sessions() as session:
        job = session.get(Job, job_id)
        job.status, job.error = status, error[:1000] if error else None
        session.commit()


def run_once(
    sessions: sessionmaker | None = None,
    *,
    adapters: dict[str, llm.Adapter] | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Run the oldest queued job. Returns False when the queue is empty."""
    sessions = sessions or make_sessions()
    with sessions() as session:
        job = session.scalar(select(Job).where(Job.status == "queued").order_by(Job.id).limit(1))
        if job is None:
            return False
        job.status = "running"
        session.commit()
        job_id, kind, target = job.id, job.kind, job.target
    log.info("job %d: %s %s", job_id, kind, target)
    pause = False
    try:
        if kind == "list":
            list_channel(sessions, target)
        elif kind == "extract":
            stats = extract_video(sessions, target, job_id=job_id, adapters=adapters,
                                  config=config)
            if stats.error:
                pause = stats.system_error
                raise RuntimeError(stats.error)
        elif kind == "check":
            check_claim(sessions, int(target), job_id=job_id, adapters=adapters, config=config)
        else:
            raise ValueError(f"unknown job kind {kind!r}")
        _finish(sessions, job_id, "done")
    except CheckFailed as exc:
        pause = exc.system_error
        _finish(sessions, job_id, "failed", str(exc))
    except Exception as exc:
        log.exception("job %d failed", job_id)
        _finish(sessions, job_id, "failed", f"{type(exc).__name__}: {exc}")
        if kind == "extract":
            with sessions() as session:
                video = session.get(Video, target)
                if video is not None and video.extract_status in ("queued", "running"):
                    video.extract_status = "failed"
                    video.extract_error = str(exc)[:500]
                    session.commit()
    if pause:
        log.warning("system error: pausing %.0f s", SYSTEM_ERROR_PAUSE)
        time.sleep(SYSTEM_ERROR_PAUSE)
    return True


def requeue_running(sessions: sessionmaker) -> int:
    """Jobs left ``running`` by a crashed worker go back to the queue."""
    with sessions() as session:
        jobs = list(session.scalars(select(Job).where(Job.status == "running")))
        for job in jobs:
            job.status = "queued"
        session.commit()
        return len(jobs)


def run_forever(sessions: sessionmaker | None = None, poll: float = 2.0) -> None:
    sessions = sessions or make_sessions()
    n = requeue_running(sessions)
    if n:
        log.info("%d running job(s) back to the queue", n)
    while True:
        if not run_once(sessions):
            time.sleep(poll)
