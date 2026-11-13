"""Reads for the web UI, plus the only writes it is allowed: Job rows and their status flags."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from claimcheck.models import OUTCOMES, Channel, Claim, Evidence, Job, LLMCall, Setting, Video

PAGE = 100  # videos per page of the list
OPEN_JOB = ("queued", "running")
TICKABLE = ("unchecked", "unverified")  # statuses from which a check may be requested
FINAL_JOB = ("done", "failed", "canceled")
# the order the worker takes queued jobs in (then the oldest first)
KIND_ORDER = {"list": 0, "plan": 1, "rank": 2, "check": 3, "extract": 4}
SEC_PER_CHUNK, CHUNK_SECONDS, SEC_PER_CHECK = 35, 600, 60


class VStat(Counter):
    """status -> n of a video's own takes; `.key` = how many of them are key takes."""
    key = 0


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
                vids: list[str] | None = None) -> dict[str, VStat]:
    """video id -> VStat(status -> n), own takes only (news retellings are not takes)."""
    q = (select(Claim.video_id, Claim.status, func.count(),
                func.coalesce(func.sum(case((Claim.key_take, 1), else_=0)), 0))
         .where(Claim.origin == "own").group_by(Claim.video_id, Claim.status))
    if channel_id is not None:
        q = q.join(Video, Video.id == Claim.video_id).where(Video.channel_id == channel_id)
    if vids is not None:
        q = q.where(Claim.video_id.in_(vids or [""]))
    out: dict[str, VStat] = defaultdict(VStat)
    for vid, status, n, keys in s.execute(q):
        out[vid][status] += n
        out[vid].key += int(keys)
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
    return list(s.scalars(select(Claim).where(Claim.video_id == video_id, Claim.origin == "own")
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
    """Poll while any job is queued/running, or this channel has work in flight."""
    if s.scalar(select(func.count()).select_from(Job).where(Job.status.in_(OPEN_JOB))):
        return True
    if channel_id is None:
        return False
    if s.scalar(select(func.count()).select_from(Video).where(
            Video.channel_id == channel_id, Video.extract_status.in_(OPEN_JOB))):
        return True
    q = (select(func.count()).select_from(Claim).join(Video, Video.id == Claim.video_id)
         .where(Video.channel_id == channel_id, Claim.status.in_(("queued", "checking"))))
    return bool(s.scalar(q))


def today_since() -> datetime:
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(UTC).replace(tzinfo=None)


def footer_stats(s: Session) -> dict:
    calls, tokens = s.execute(
        select(func.count(), func.coalesce(func.sum(LLMCall.tokens_in + LLMCall.tokens_out), 0))
        .where(LLMCall.created_at >= today_since())).one()
    jobs = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    failed = list(s.scalars(select(Job).where(Job.status == "failed").order_by(Job.id.desc()).limit(20)))
    return {"calls": calls, "tokens": int(tokens), "queued": jobs.get("queued", 0),
            "running": jobs.get("running", 0), "failed_n": jobs.get("failed", 0), "failed": failed}


def rec_videos(s: Session, channel_id: str, limit: int = 8) -> list[Video]:
    """Videos the plan job recommends, best first."""
    return list(s.scalars(select(Video).where(Video.channel_id == channel_id, Video.plan_rank.is_not(None))
                          .order_by(Video.plan_rank, Video.position).limit(limit)))


def is_paused(s: Session) -> bool:
    row = s.get(Setting, "paused")
    return bool(row and row.value.strip() == "1")


def today_by_role(s: Session) -> list[tuple[str, int, int, float]]:
    """(role, calls, tokens, cost) for today's LLM calls."""
    q = (select(LLMCall.role, func.count(), func.coalesce(func.sum(LLMCall.tokens_in + LLMCall.tokens_out), 0),
                func.coalesce(func.sum(LLMCall.cost_usd), 0.0))
         .where(LLMCall.created_at >= today_since()).group_by(LLMCall.role).order_by(LLMCall.role))
    return [(r, int(n), int(t), float(c)) for r, n, t, c in s.execute(q)]


def jobs_overview(s: Session) -> dict:
    """Running first, then queued in the order the worker takes them, then the last 10 finished."""
    running = list(s.scalars(select(Job).where(Job.status == "running").order_by(Job.started_at, Job.id)))
    queued = list(s.scalars(select(Job).where(Job.status == "queued")))
    queued.sort(key=lambda j: (KIND_ORDER.get(j.kind, 9), j.id))
    recent = list(s.scalars(select(Job).where(Job.status.in_(FINAL_JOB))
                            .order_by(func.coalesce(Job.finished_at, Job.updated_at).desc(), Job.id.desc()).limit(10)))
    return {"running": running, "queued": queued, "recent": recent}


def job_labels(s: Session, jobs: list[Job]) -> dict[int, dict]:
    """Human names of what each job works on, plus the data needed for a fallback estimate."""
    by_kind: dict[str, set] = defaultdict(set)
    for j in jobs:
        by_kind[j.kind].add(j.target)
    vids = videos_by_ids(s, list(by_kind["extract"] | by_kind["rank"]))
    chans = {c.id: c for c in s.scalars(select(Channel))}
    by_url = {c.url: c for c in chans.values()}
    claim_ids = [int(t) for t in by_kind["check"] if t.isdigit()]
    claims = claims_by_ids(s, claim_ids)
    out: dict[int, dict] = {}
    for j in jobs:
        label, dur = j.target, None
        if j.kind in ("extract", "rank") and j.target in vids:
            label, dur = vids[j.target].title, vids[j.target].duration
        elif j.kind == "plan" and j.target in chans:
            label = chans[j.target].title or j.target
        elif j.kind == "list" and j.target in by_url:
            label = by_url[j.target].title or j.target
        elif j.kind == "check" and j.target.isdigit() and int(j.target) in claims:
            label = claims[int(j.target)].text
        out[j.id] = {"label": label, "duration": dur}
    return out


def est_extract_seconds(duration: int | None) -> int | None:
    if not duration:
        return None
    return round(-(-duration // CHUNK_SECONDS) * SEC_PER_CHUNK)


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


def request_rank(s: Session, video_id: str) -> str:
    """Queue a rank job for a video that has takes. Returns 'ok' | 'busy' | 'missing' | 'empty'."""
    v = s.get(Video, video_id)
    if v is None:
        return "missing"
    if v.rank_status in OPEN_JOB or has_open_job(s, "rank", video_id):
        return "busy"
    if not s.scalar(select(func.count()).select_from(Claim).where(Claim.video_id == video_id, Claim.origin == "own")):
        return "empty"
    v.rank_status = "queued"
    s.add(Job(kind="rank", target=video_id, status="queued"))
    return "ok"


def request_plan(s: Session, channel_id: str) -> bool:
    return enqueue(s, "plan", channel_id)


def set_paused(s: Session, paused: bool) -> None:
    row = s.get(Setting, "paused")
    if row is None:
        s.add(Setting(key="paused", value="1" if paused else "0"))
    else:
        row.value = "1" if paused else "0"


def cancel_job(s: Session, job_id: int) -> bool:
    """Ask the worker to stop a queued or running job; the worker marks it canceled."""
    j = s.get(Job, job_id)
    if j is None or j.status not in OPEN_JOB or j.cancel_requested:
        return False
    j.cancel_requested = True
    return True


def cancel_queued(s: Session) -> int:
    """Cancel every queued job (running ones keep going)."""
    n = 0
    for j in s.scalars(select(Job).where(Job.status == "queued", Job.cancel_requested.is_(False))):
        j.cancel_requested = True
        n += 1
    return n


def retry_job(s: Session, job_id: int) -> bool:
    """A fresh job with the same kind and target, with the same flags the normal action sets."""
    j = s.get(Job, job_id)
    if j is None or j.status not in ("failed", "canceled") or has_open_job(s, j.kind, j.target):
        return False
    if j.kind == "extract":
        return request_extract(s, j.target) == "ok"
    if j.kind == "rank":
        return request_rank(s, j.target) == "ok"
    if j.kind == "check":
        c = s.get(Claim, int(j.target)) if j.target.isdigit() else None
        if c is None or c.status in OUTCOMES:
            return False
        c.status = "queued"
    return enqueue(s, j.kind, j.target)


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
