"""Run both backends on one account and report what each one returned.

Does not touch the database. Writes a markdown report to
data/tiktok/reports/compare-<username>.md and prints it.

Usage:
    tiktokpars-compare @username [--limit 10]
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..backends import fetch
from ..config import BACKENDS, load_settings
from ..records import AccountRecord, VideoRecord, normalize_username

VIDEO_FIELDS = (
    "description", "posted_at", "duration", "views", "likes",
    "comments", "shares", "saves", "music_title", "hashtags",
)
ACCOUNT_FIELDS = (
    "user_id", "sec_uid", "nickname", "bio", "verified",
    "followers", "following", "total_likes", "video_count",
)


@dataclass
class Result:
    backend: str
    seconds: float
    account: AccountRecord | None = None
    videos: list[VideoRecord] = field(default_factory=list)
    error: str | None = None


def run_backend(backend: str, settings, username: str, limit: int) -> Result:
    started = time.monotonic()
    try:
        account, videos = fetch(backend, settings, username, limit=limit)
    except Exception as exc:  # noqa: BLE001 - report any backend failure
        return Result(backend, time.monotonic() - started, error=f"{type(exc).__name__}: {exc}")
    return Result(backend, time.monotonic() - started, account, videos)


def _filled(value) -> bool:
    return value not in (None, "", [])


def render(username: str, limit: int, results: list[Result]) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    names = [r.backend for r in results]
    out = [f"# @{username}: ytdlp vs tiktokapi", "", f"{now}, limit {limit}", ""]

    out += ["| | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    out.append("| status | " + " | ".join("ok" if not r.error else "FAILED" for r in results) + " |")
    out.append("| time, s | " + " | ".join(f"{r.seconds:.1f}" for r in results) + " |")
    out.append("| videos | " + " | ".join(str(len(r.videos)) for r in results) + " |")
    out.append("")

    for r in results:
        if r.error:
            out += [f"**{r.backend} error:** {r.error}", ""]

    out += ["## Account fields", "", "| field | " + " | ".join(names) + " |",
            "|---|" + "---|" * len(names)]
    for name in ACCOUNT_FIELDS:
        cells = [
            str(getattr(r.account, name)) if r.account and _filled(getattr(r.account, name))
            else "-"
            for r in results
        ]
        out.append(f"| {name} | " + " | ".join(c[:40] for c in cells) + " |")
    out.append("")

    out += ["## Video field coverage (filled / total)", "",
            "| field | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for name in VIDEO_FIELDS:
        cells = []
        for r in results:
            filled = sum(_filled(getattr(v, name)) for v in r.videos)
            cells.append(f"{filled}/{len(r.videos)}" if r.videos else "-")
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    out.append("")

    ok = [r for r in results if r.videos]
    if len(ok) == 2:
        a, b = ok
        by_id_a = {v.video_id: v for v in a.videos}
        by_id_b = {v.video_id: v for v in b.videos}
        common = sorted(set(by_id_a) & set(by_id_b), reverse=True)
        out += ["## Same videos, counters side by side", "",
                (f"{len(common)} common ids; only {a.backend}: {len(set(by_id_a) - set(by_id_b))}, "
                f"only {b.backend}: {len(set(by_id_b) - set(by_id_a))}"), "",
                (f"| video_id | views {a.backend} | views {b.backend} | "
                f"likes {a.backend} | likes {b.backend} |"),
                "|---|---|---|---|---|"]
        for vid in common[:15]:
            va, vb = by_id_a[vid], by_id_b[vid]
            out.append(f"| {vid} | {va.views} | {vb.views} | {va.likes} | {vb.likes} |")
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-compare", description=__doc__.split("\n")[0])
    p.add_argument("account")
    p.add_argument("--limit", type=int, default=10)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    settings = load_settings()
    username = normalize_username(args.account)
    results = [run_backend(b, settings, username, args.limit) for b in BACKENDS]
    report = render(username, args.limit, results)

    path = Path(settings.reports_dir) / f"compare-{username}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"\nreport saved to {path}")
    return 0 if all(not r.error for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
