"""claimcheck command line."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime

from sqlalchemy import func, select

from .check import CheckFailed, check_claim
from .extract import extract_video, format_ts
from .models import Claim, Evidence, Job, LLMCall, Video, make_sessions
from .plan import plan_channel
from .rank import rank_video
from .sources import list_channel
from .worker import cancel_job, run_forever, set_paused


def _cmd_list(args: argparse.Namespace) -> int:
    sessions = make_sessions()
    channel = list_channel(sessions, args.url, limit=args.limit)
    with sessions() as session:
        videos = list(session.scalars(
            select(Video).where(Video.channel_id == channel.id).order_by(Video.position)))
    print(f"{channel.id} ({channel.title}): {len(videos)} videos")
    for v in videos:
        dur = f"{v.duration // 60} min" if v.duration else "?"
        date = v.published_at.date().isoformat() if v.published_at else "?"
        print(f"  {v.position:>2}  {v.id}  {date}  {dur:>8}  {v.views or 0:>8} views  {v.title}")
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    sessions = make_sessions()
    stats = extract_video(sessions, args.video_id, max_chunks=args.max_chunks)
    print(f"chunks: {stats.chunks} (failed {stats.chunks_failed})")
    print(f"claims from the model: {stats.claims_raw}, dropped by validation: {stats.dropped}, "
          f"merged as repeats: {stats.merged}, kept: {stats.kept}")
    print(f"by type: {stats.by_type}, by origin: {stats.by_origin}")
    print(f"tokens: in {stats.tokens_in}, out {stats.tokens_out}, cost ${stats.cost_usd:.3f}")
    if stats.error:
        print(f"ERROR: {stats.error}")
        return 1
    with sessions() as session:
        claims = session.scalars(select(Claim).where(Claim.video_id == args.video_id)
                                 .order_by(Claim.t_start))
        for c in claims:
            print(f"\n#{c.id} [{format_ts(c.t_start)}] {c.origin} {c.type} x{c.repeats}"
                  f"{' checkable' if c.checkable else ''}\n  {c.text}\n  «{c.quote}»")
            if c.news_context:
                print(f"  news: {c.news_context}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    sessions = make_sessions()
    try:
        out = check_claim(sessions, args.claim_id)
    except CheckFailed as exc:
        print(f"ERROR: {exc}")
        return 1
    print(f"{out.status}: {out.note}")
    with sessions() as session:
        for ev in session.scalars(select(Evidence).where(Evidence.claim_id == args.claim_id)):
            print(f"  - [{ev.kind}] {ev.url}\n    {ev.title}\n    «{ev.quote}»\n    {ev.note}")
    print(f"tokens: in {out.tokens_in}, out {out.tokens_out}")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    stats = plan_channel(make_sessions(), args.channel_id)
    if stats.error:
        print(f"ERROR: {stats.error}")
        return 1
    for vid, rank, reason in stats.picks:
        print(f"  {rank}. {vid}  {reason}")
    print(f"tokens: in {stats.tokens_in}, out {stats.tokens_out}, cost ${stats.cost_usd:.3f}")
    return 0


def _cmd_rank(args: argparse.Namespace) -> int:
    sessions = make_sessions()
    stats = rank_video(sessions, args.video_id)
    if stats.error:
        print(f"ERROR: {stats.error}")
        return 1
    print(stats.report())
    print(f"tokens: in {stats.tokens_in}, out {stats.tokens_out}, cost ${stats.cost_usd:.3f}")
    with sessions() as session:
        keys = session.scalars(select(Claim).where(
            Claim.video_id == args.video_id, Claim.key_take.is_(True))
            .order_by(Claim.priority.desc()))
        for c in keys:
            print(f"\n#{c.id} [{format_ts(c.t_start)}] {c.type} w={c.weight} s={c.suspicion} "
                  f"p={c.priority}  {c.rank_reason}\n  {c.text}")
    return 0


def _cmd_jobs(args: argparse.Namespace) -> int:
    with make_sessions()() as session:
        rows = list(session.scalars(select(Job).order_by(Job.id.desc()).limit(args.limit)))
    print(f"{'id':>4}  {'kind':<8} {'target':<22} {'status':<9} {'progress':<12} "
          f"{'tokens in/out':<16} {'cost':>7}  estimate")
    for j in reversed(rows):
        est = (f"~{j.est_seconds}s ~{j.est_tokens} tok" if j.est_seconds is not None else "-")
        print(f"{j.id:>4}  {j.kind:<8} {j.target[:22]:<22} {j.status:<9} {(j.progress or '-'):<12} "
              f"{j.tokens_in}/{j.tokens_out:<10} ${j.cost_usd:>6.3f}  {est}")
    return 0


def _cmd_cancel(args: argparse.Namespace) -> int:
    try:
        print(cancel_job(make_sessions(), args.job_id))
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    set_paused(make_sessions(), True)
    print("paused: the worker takes no new jobs")
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    set_paused(make_sessions(), False)
    print("resumed")
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    run_forever(make_sessions())
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    sessions = make_sessions()
    day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    with sessions() as session:
        print(f"videos: {session.scalar(select(func.count()).select_from(Video))}")
        print("claims by status:")
        for status, n in session.execute(select(Claim.status, func.count()).group_by(Claim.status)):
            print(f"  {status}: {n}")
        print("jobs by status:")
        for status, n in session.execute(select(Job.status, func.count()).group_by(Job.status)):
            print(f"  {status}: {n}")
        print("LLM calls today (UTC):")
        rows = session.execute(
            select(LLMCall.provider, LLMCall.model, func.count(), func.sum(LLMCall.tokens_in),
                   func.sum(LLMCall.tokens_out))
            .where(LLMCall.created_at >= day).group_by(LLMCall.provider, LLMCall.model))
        for provider, model, n, tin, tout in rows:
            print(f"  {provider}:{model}: {n} calls, {tin or 0} tokens in, {tout or 0} tokens out")
        print("cost per role today (UTC):")
        for role, n, cost in session.execute(
                select(LLMCall.role, func.count(), func.sum(LLMCall.cost_usd))
                .where(LLMCall.created_at >= day).group_by(LLMCall.role)):
            print(f"  {role}: {n} calls, ${(cost or 0):.3f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="claimcheck")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("list", help="list a channel's newest videos")
    p.add_argument("url")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(func=_cmd_list)
    p = sub.add_parser("extract", help="extract takes from one video")
    p.add_argument("video_id")
    p.add_argument("--max-chunks", type=int, default=None)
    p.set_defaults(func=_cmd_extract)
    p = sub.add_parser("plan", help="a strong model picks the videos of a channel to process first")
    p.add_argument("channel_id")
    p.set_defaults(func=_cmd_plan)
    p = sub.add_parser("rank", help="a strong model weighs the takes of one video")
    p.add_argument("video_id")
    p.set_defaults(func=_cmd_rank)
    p = sub.add_parser("jobs", help="the job table")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=_cmd_jobs)
    p = sub.add_parser("cancel", help="cancel a job")
    p.add_argument("job_id", type=int)
    p.set_defaults(func=_cmd_cancel)
    p = sub.add_parser("pause", help="the worker takes no new jobs")
    p.set_defaults(func=_cmd_pause)
    p = sub.add_parser("resume", help="let the worker take jobs again")
    p.set_defaults(func=_cmd_resume)
    p = sub.add_parser("check", help="fact-check one claim")
    p.add_argument("claim_id", type=int)
    p.set_defaults(func=_cmd_check)
    p = sub.add_parser("worker", help="run the job queue worker")
    p.set_defaults(func=_cmd_worker)
    p = sub.add_parser("status", help="counts of videos, claims, jobs, LLM calls")
    p.set_defaults(func=_cmd_status)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
