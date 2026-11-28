"""The «useful video» feed pipeline: daemon, one-off runs, status, channels in the feed.

Usage:
    tiktokpars-pipeline daemon                      # what the LaunchAgent runs
    tiktokpars-pipeline run --once [--stage distill] [--max 3]
    tiktokpars-pipeline status [--json]
    tiktokpars-pipeline enqueue <video-url-or-id> [--stage distill]
    tiktokpars-pipeline watch <channel> [--backlog 5]  /  unwatch <channel>
    tiktokpars-pipeline install-agent  /  uninstall-agent
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from string import Template
from typing import Any

from sqlalchemy import delete, func, select

from ..config import PROJECT_ROOT, load_settings
from ..db.models import LLMCall, QuotaSnapshot, Video, WatchedChannel
from ..distill import burn, pipeline, queue, vibe_quota
from ..distill import settings as cfg
from ..distill.notify import make_event_handler
from ..media import video_info
from ..service import Store, _store_single_video
from ..targets import parse_channel, parse_video

LABEL = "com.tiktokpars.pipeline"
TEMPLATE = PROJECT_ROOT / "deploy" / f"{LABEL}.plist.template"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
BASE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

Runner = Callable[..., Any]


# --- status ---------------------------------------------------------------------


def _age(ts: datetime | None) -> float | None:
    return None if ts is None else round((datetime.now(UTC) - ts).total_seconds(), 1)


def status_data(store: Store) -> dict[str, Any]:
    sessions = store.sessions
    since = pipeline.local_midnight(datetime.now().astimezone().date())
    tokens = (LLMCall.input_tokens + LLMCall.output_tokens + LLMCall.cache_create
              + LLMCall.cache_read)
    with sessions() as session:
        by_stage = {
            stage: {"calls": calls, "tokens": int(tok or 0), "cost_usd": round(cost or 0.0, 4)}
            for stage, calls, tok, cost in session.execute(
                select(LLMCall.stage, func.count(), func.sum(tokens), func.sum(LLMCall.cost_usd))
                .where(LLMCall.ts >= since).group_by(LLMCall.stage)
            )
        }
        quota = session.scalar(select(QuotaSnapshot).order_by(QuotaSnapshot.id.desc()).limit(1))
        watched = [f"{w.platform}:@{w.username}"
                   for w in session.scalars(select(WatchedChannel).order_by(WatchedChannel.id))]
    heartbeat = cfg.get_time(sessions, cfg.HEARTBEAT)
    return {
        "counts": queue.counts(sessions),
        "heartbeat": heartbeat.isoformat() if heartbeat else None,
        "heartbeat_age_s": _age(heartbeat),
        "last_discover_at": (t.isoformat() if (t := cfg.get_time(sessions, cfg.LAST_DISCOVER_AT))
                             else None),
        "quota": None if quota is None else {
            "ts": quota.ts.isoformat(), "five_hour": quota.five_hour,
            "seven_day": quota.seven_day,
            "five_hour_resets_at": quota.five_hour_resets_at and quota.five_hour_resets_at.isoformat(),
            "seven_day_resets_at": quota.seven_day_resets_at and quota.seven_day_resets_at.isoformat(),
        },
        "today": {
            "calls": sum(v["calls"] for v in by_stage.values()),
            "tokens": sum(v["tokens"] for v in by_stage.values()),
            "cost_usd": round(sum(v["cost_usd"] for v in by_stage.values()), 4),
            "by_stage": by_stage,
        },
        "watched": watched,
        "settings": cfg.get_all(sessions),
        "llm_backend": store.settings.llm_backend,
        "vibe_budget": (vibe_quota.snapshot(sessions)
                        if store.settings.llm_backend == "vibe" else None),
    }


def _print_status(data: dict[str, Any]) -> None:
    age = data["heartbeat_age_s"]
    print("воркер: " + ("не запущен" if age is None else f"пульс {age:.0f} с назад"))
    print("каналы в ленте: " + (", ".join(data["watched"]) or "нет"))
    print("\nэтап        " + " ".join(f"{s:>8}" for s in queue.STATUSES))
    for stage, row in data["counts"].items():
        print(f"{stage:<11} " + " ".join(f"{row.get(s, 0):>8}" for s in queue.STATUSES))
    today = data["today"]
    print(f"\nсегодня: {today['calls']} вызовов, {today['tokens']} токенов, "
          f"${today['cost_usd']:.2f} по прайсу")
    for stage, v in today["by_stage"].items():
        print(f"  {stage}: {v['calls']} вызовов, {v['tokens']} токенов")
    q = data["quota"]
    vb = data.get("vibe_budget")
    if vb and not vb["month_budget"]:
        print(f"Vibe: без лимита, за месяц {vb['month_used']:,} токенов, "
              f"за 5 ч {vb['window_used']:,}")
        return
    if q:
        five = f"{q['five_hour'] * 100:.0f}%" if q["five_hour"] is not None else "?"
        week = f"{q['seven_day'] * 100:.0f}%" if q["seven_day"] is not None else "?"
        long_name = "месяц" if data.get("llm_backend") == "vibe" else "неделя"
        print(f"квота: 5 ч {five}, {long_name} {week} (снимок {q['ts']})")
    if vb:
        print(f"бюджет Vibe: месяц {vb['month_used']:,} из {vb['month_budget']:,} токенов, "
              f"окно 5 ч {vb['window_used']:,} из {vb['window_budget']:,}")


# --- launchd ----------------------------------------------------------------------


def render_plist(claude_bin: str, repo: Path = PROJECT_ROOT) -> str:
    claude = shutil.which(claude_bin) or claude_bin
    if not Path(claude).is_absolute():
        raise SystemExit(f"claude not found ({claude_bin!r}); set TT_CLAUDE_BIN to an absolute path")
    path = BASE_PATH
    claude_dir = str(Path(claude).parent)
    if claude_dir not in path.split(":"):
        path = f"{claude_dir}:{path}"
    return Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        program=str(repo / ".venv" / "bin" / "tiktokpars-pipeline"),
        repo=str(repo),
        claude_bin=claude,
        path=path,
        log=str(repo / "data" / "logs" / "pipeline.log"),
    )


def install_agent(
    claude_bin: str,
    *,
    target_dir: Path = AGENTS_DIR,
    runner: Runner = subprocess.run,
    uid: int | None = None,
    repo: Path = PROJECT_ROOT,
) -> Path:
    uid = os.getuid() if uid is None else uid
    content = render_plist(claude_bin, repo)
    (repo / "data" / "logs").mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    plist = target_dir / f"{LABEL}.plist"
    plist.write_text(content, encoding="utf-8")
    # Re-install = replace: an already loaded agent must go first (error if none is fine).
    runner(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], check=False, capture_output=True)
    runner(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], check=True)
    return plist


def uninstall_agent(
    *, target_dir: Path = AGENTS_DIR, runner: Runner = subprocess.run, uid: int | None = None
) -> Path:
    uid = os.getuid() if uid is None else uid
    plist = target_dir / f"{LABEL}.plist"
    runner(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], check=False, capture_output=True)
    plist.unlink(missing_ok=True)
    return plist


# --- commands ---------------------------------------------------------------------


def _enqueue(store: Store, value: str, stage: str) -> str:
    ref = parse_video(value)
    video_id = ref.video_id if ref else value
    with store.sessions() as session:
        known = session.get(Video, video_id) is not None
    if not known:
        if not ref:
            raise SystemExit(f"video {value} is not in the database; pass its URL")
        stored = _store_single_video(store, video_info(store.settings, ref.url))
        if stored is None:
            raise SystemExit(f"cannot read the channel of {value}")
        video_id = stored.video_id
    queue.enqueue(store.sessions, video_id, stage, priority=50, reset=True)
    return video_id


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-pipeline", description=__doc__.split("\n")[0])
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="run the pipeline until stopped (LaunchAgent)")
    run = sub.add_parser("run", help="process what is queued now, then exit")
    run.add_argument("--once", action="store_true", help="(the only mode; kept for clarity)")
    run.add_argument("--stage", action="append", choices=queue.STAGES,
                     help="only these stages (repeatable); no discover then")
    run.add_argument("--max", type=int, help="at most N items per stage")
    st = sub.add_parser("status", help="queue counts, heartbeat, quota, today's tokens")
    st.add_argument("--json", action="store_true")
    enq = sub.add_parser("enqueue", help="put a video into the pipeline by hand")
    enq.add_argument("video")
    enq.add_argument("--stage", default="transcribe", choices=queue.STAGES)
    w = sub.add_parser("watch", help="add a channel to the feed")
    w.add_argument("channel")
    w.add_argument("--backlog", type=int, default=5, help="latest videos to take on adding")
    uw = sub.add_parser("unwatch", help="take a channel out of the feed")
    uw.add_argument("channel")
    bp = sub.add_parser("burn", help="«жечь»: spend the 5-hour window on digs / old videos / PoC")
    bp.add_argument("action", choices=("start", "stop", "status"))
    se = sub.add_parser("settings", help="show pipeline settings, or set one: settings KEY VALUE")
    se.add_argument("key", nargs="?")
    se.add_argument("value", nargs="?")
    sub.add_parser("install-agent", help="install and start the LaunchAgent")
    sub.add_parser("uninstall-agent", help="stop and remove the LaunchAgent")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose or args.cmd in ("daemon", "run") else logging.WARNING,
        format="%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    settings = load_settings()

    if args.cmd == "install-agent":
        plist = install_agent(settings.claude_bin)
        print(f"установлен {plist}; логи: data/logs/pipeline.log")
        return 0
    if args.cmd == "uninstall-agent":
        print(f"удалён {uninstall_agent()}")
        return 0

    store = Store(settings)
    if args.cmd == "daemon":
        return pipeline.run_daemon(store, on_event=make_event_handler(store))
    if args.cmd == "run":
        done = pipeline.run_once(store, max_per_stage=args.max, stages=args.stage,
                                 on_event=make_event_handler(store))
        if done is not None:
            print(json.dumps({"processed": done}, ensure_ascii=False))
        return 0
    if args.cmd == "burn":
        on_event = make_event_handler(store)
        if args.action == "start":
            state = burn.start(store.sessions)
            on_event("burn_started", until=state["until"], cap=state["cap"])
        elif args.action == "stop":
            if burn.is_active(store.sessions):
                on_event("burn_done", reason="manual")
            burn.stop(store.sessions)
        print(json.dumps(burn.status(store.sessions), ensure_ascii=False))
        return 0
    if args.cmd == "settings":
        if args.key is None:
            for key, value in cfg.get_all(store.sessions).items():
                print(f"{key} = {value}")
            return 0
        if args.value is None:
            print(cfg.get(store.sessions, args.key))
            return 0
        try:
            print(f"{args.key} = {cfg.set_value(store.sessions, args.key, args.value)}")
        except (KeyError, ValueError) as exc:
            print(f"ошибка: {exc}", file=sys.stderr)
            return 2
        if args.key.startswith("vibe_") and settings.llm_backend == "vibe":
            vibe_quota.record(store.sessions)  # the web page and burn see the new budget now
        return 0
    if args.cmd == "status":
        data = status_data(store)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        else:
            _print_status(data)
        return 0
    if args.cmd == "enqueue":
        print(f"{_enqueue(store, args.video, args.stage)} -> {args.stage}")
        return 0

    channel = parse_channel(args.channel)
    with store.sessions() as session:
        existing = session.scalar(select(WatchedChannel).where(
            WatchedChannel.platform == channel.platform, WatchedChannel.username == channel.handle))
        if args.cmd == "watch":
            if existing is not None:
                print(f"{channel.label} уже в ленте")
                return 0
            session.add(WatchedChannel(platform=channel.platform, username=channel.handle,
                                       backlog_n=max(args.backlog, 0)))
            session.commit()
            print(f"{channel.label} добавлен в ленту; обработается при следующем обходе")
            return 0
        session.execute(delete(WatchedChannel).where(
            WatchedChannel.platform == channel.platform, WatchedChannel.username == channel.handle))
        session.commit()
    print(f"{channel.label} убран из ленты" if existing else f"{channel.label} не был в ленте")
    return 0


if __name__ == "__main__":
    sys.exit(main())
