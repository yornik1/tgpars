"""Reads for the web UI, plus the only writes it is allowed: Job rows and their status flags."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from claimcheck.models import OUTCOMES, Channel, Claim, Evidence, Job, LLMCall, Video

PAGE = 100  # videos per page of the list
OPEN_JOB = ("queued", "running")
TICKABLE = ("unchecked", "unverified")  # statuses from which a check may be requested


# ---------------------------------------------------------------- reads

def channels(s: Session) -> list[Channel]:
    return list(s.scalars(select(Channel).order_by(Channel.added_at, Channel.id)))


def pick_channel(chs: list[Channel], wanted: str | None) -> Channel | None:
    for c in chs:
        if c.id == wanted:
            return c
    return chs[0] if chs else None


def list_jobs_to_show(s: Session, chs: list[Channel]) -> list[Job]:
    """Channel-listing jobs worth showing: in progress, or recently failed and still no channel."""
    urls = {c.url for c in chs}
    now = datetime.now(UTC).replace(tzinfo=None)
    seen: set[str] = set()
    out: list[Job] = []
    for j in s.scalars(select(Job).where(Job.kind == "list").order_by(Job.id.desc()).limit(60)):
        if j.target in seen:
            continue
        seen.add(j.target)
        if j.status in OPEN_JOB:
            out.append(j)
        elif j.status == "failed" and j.target not in urls:
            created = j.created_at.replace(tzinfo=None) if j.created_at else now
            if now - created < timedelta(days=2):
                out.append(j)
    return out


def video_ids(s: Session, channel_id: str, offset: int, limit: int) -> list[str]:
    q = (select(Video.id).where(Video.channel_id == channel_id)
         .order_by(Video.position, Video.id).offset(offset).limit(limit))
    return list(s.scalars(q))


def videos_by_ids(s: Session, ids: list[str]) -> dict[str, Video]:
    if not ids:
        return {}
    return {v.id: v for v in s.scalars(select(Video).where(Video.id.in_(ids)))}


def videos_page(s: Session, channel_id: str, offset: int, limit: int) -> list[Video]:
    q = (select(Video).where(Video.channel_id == channel_id)
         .order_by(Video.position, Video.id).offset(offset).limit(limit))
    return list(s.scalars(q))


def video_total(s: Session, channel_id: str) -> int:
    return s.scalar(select(func.count()).select_from(Video).where(Video.channel_id == channel_id)) or 0


def claim_stats(s: Session, channel_id: str | None = None,
                vids: list[str] | None = None) -> dict[str, Counter]:
    """video id -> Counter(status -> n)."""
    q = select(Claim.video_id, Claim.status, func.count()).group_by(Claim.video_id, Claim.status)
    if channel_id is not None:
        q = q.join(Video, Video.id == Claim.video_id).where(Video.channel_id == channel_id)
    if vids is not None:
        q = q.where(Claim.video_id.in_(vids or [""]))
    out: dict[str, Counter] = defaultdict(Counter)
    for vid, status, n in s.execute(q):
        out[vid][status] += n
    return out


def channel_totals(stats: dict[str, Counter], n_videos: int) -> dict:
    total = sum(sum(c.values()) for c in stats.values())
    outcomes = Counter()
    inflight = 0
    for c in stats.values():
        for k, n in c.items():
            if k in OUTCOMES:
                outcomes[k] += n
            elif k in ("queued", "checking"):
                inflight += n
    return {"videos": n_videos, "claims": total, "checked": sum(outcomes.values()),
            "outcomes": outcomes, "inflight": inflight}


def video_claims(s: Session, video_id: str) -> list[Claim]:
    return list(s.scalars(select(Claim).where(Claim.video_id == video_id)
                          .order_by(Claim.t_start, Claim.id)))


def claims_by_ids(s: Session, ids: list[int]) -> dict[int, Claim]:
    if not ids:
        return {}
    return {c.id: c for c in s.scalars(select(Claim).where(Claim.id.in_(ids)))}


def evidence_for(s: Session, claim_ids: list[int]) -> dict[int, list[Evidence]]:
    out: dict[int, list[Evidence]] = defaultdict(list)
    if claim_ids:
        for e in s.scalars(select(Evidence).where(Evidence.claim_id.in_(claim_ids)).order_by(Evidence.id)):
            out[e.claim_id].append(e)
    return out


def is_active(s: Session, channel_id: str | None) -> bool:
    if s.scalar(select(func.count()).select_from(Job).where(Job.kind == "list", Job.status.in_(OPEN_JOB))):
        return True
    if channel_id is None:
        return False
    if s.scalar(select(func.count()).select_from(Video).where(
            Video.channel_id == channel_id, Video.extract_status.in_(OPEN_JOB))):
        return True
    q = (select(func.count()).select_from(Claim).join(Video, Video.id == Claim.video_id)
         .where(Video.channel_id == channel_id, Claim.status.in_(("queued", "checking"))))
    return bool(s.scalar(q))


def footer_stats(s: Session) -> dict:
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = local_midnight.astimezone(UTC).replace(tzinfo=None)
    calls, tokens = s.execute(
        select(func.count(), func.coalesce(func.sum(LLMCall.tokens_in + LLMCall.tokens_out), 0))
        .where(LLMCall.created_at >= since)).one()
    jobs = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    failed = list(s.scalars(select(Job).where(Job.status == "failed").order_by(Job.id.desc()).limit(20)))
    return {"calls": calls, "tokens": int(tokens), "queued": jobs.get("queued", 0),
            "running": jobs.get("running", 0), "failed_n": jobs.get("failed", 0), "failed": failed}


# ---------------------------------------------------------------- writes (Job rows + flags only)

def has_open_job(s: Session, kind: str, target: str) -> bool:
    return bool(s.scalar(select(func.count()).select_from(Job).where(
        Job.kind == kind, Job.target == target, Job.status.in_(OPEN_JOB))))


def enqueue(s: Session, kind: str, target: str) -> bool:
    """Insert a queued Job unless an identical one is already queued/running."""
    if has_open_job(s, kind, target):
        return False
    s.add(Job(kind=kind, target=target, status="queued"))
    return True


def normalize_channel_url(raw: str) -> str | None:
    """Accept a youtube.com URL or a bare @handle; return an https URL or None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("@") and " " not in raw and len(raw) > 1:
        return f"https://www.youtube.com/{raw}"
    if "://" not in raw and raw.split("/")[0].lower().endswith(("youtube.com", "youtu.be")):
        raw = "https://" + raw
    p = urlparse(raw)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not (host == "youtu.be" or host.endswith("youtube.com")):
        return None
    if len(p.path.strip("/")) == 0:
        return None
    return raw


def request_extract(s: Session, video_id: str) -> str:
    """Returns 'ok' | 'busy' | 'missing'."""
    v = s.get(Video, video_id)
    if v is None:
        return "missing"
    if v.extract_status in OPEN_JOB or has_open_job(s, "extract", video_id):
        return "busy"
    v.extract_status = "queued"
    v.extract_error = None
    s.add(Job(kind="extract", target=video_id, status="queued"))
    return "ok"


def request_checks(s: Session, claim_ids: list[int]) -> int:
    """Queue a check for every eligible claim; returns how many were queued."""
    n = 0
    for c in claims_by_ids(s, claim_ids).values():
        if not c.checkable or c.status not in TICKABLE:
            continue
        if not enqueue(s, "check", str(c.id)):
            continue
        c.status = "queued"
        n += 1
    return n
