"""Small helpers shared by the pipeline stages and the worker: job progress, totals, cancel flag."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from .models import Job, LLMCall


def set_progress(sessions: sessionmaker, job_id: int | None, text: str) -> None:
    if job_id is None:
        return
    with sessions() as session:
        job = session.get(Job, job_id)
        if job is not None:
            job.progress = text[:64]
            session.commit()


def cancel_requested(sessions: sessionmaker, job_id: int | None) -> bool:
    """Re-read the flag from the database: the web or the CLI may have set it meanwhile."""
    if job_id is None:
        return False
    with sessions() as session:
        return bool(session.scalar(select(Job.cancel_requested).where(Job.id == job_id)))


def refresh_totals(sessions: sessionmaker, job_id: int | None) -> None:
    """Job tokens and cost = the sum of its llm_calls rows."""
    if job_id is None:
        return
    with sessions() as session:
        tin, tout, cost = session.execute(
            select(func.coalesce(func.sum(LLMCall.tokens_in), 0),
                   func.coalesce(func.sum(LLMCall.tokens_out), 0),
                   func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
            .where(LLMCall.job_id == job_id)).one()
        job = session.get(Job, job_id)
        if job is not None:
            job.tokens_in, job.tokens_out, job.cost_usd = int(tin), int(tout), float(cost)
            session.commit()
