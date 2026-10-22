"""Collect the latest videos of TikTok / YouTube channels into data/tiktok.db.

Read-only: only public data is fetched. Each run upserts the current state and
appends a stats snapshot, so re-running it (e.g. from cron) builds a growth
history per video.

Usage:
    tiktokpars-collect                          # channels from TT_TARGET_ACCOUNTS
    tiktokpars-collect @user1 user2 --limit 50  # TikTok
    tiktokpars-collect yt:@veritasium           # YouTube (or a youtube.com/@… URL)
    tiktokpars-collect @user --backend both     # TikTok via ytdlp + tiktokapi
    tiktokpars-collect @user --download         # also save the mp4s
"""

from __future__ import annotations

import argparse
import logging
import sys

from ..config import load_settings, parse_backends
from ..service import Store, collect_channel
from ..targets import parse_channel

log = logging.getLogger("tiktokpars.collect")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tiktokpars-collect", description=__doc__.split("\n")[0])
    p.add_argument("channels", nargs="*", help="@username, yt:@handle or a channel URL")
    p.add_argument("--backend", help="ytdlp, tiktokapi or both (default: TT_BACKEND)")
    p.add_argument("--limit", type=int, help="latest videos per channel, 0 = all")
    p.add_argument("--download", action="store_true", help="download mp4s too")
    p.add_argument("--no-thumbs", action="store_true", help="do not cache cover images")
    p.add_argument("--no-raw", action="store_true", help="do not store raw backend JSON")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    raw = args.channels or settings.target_accounts
    if not raw:
        log.error("no channels: pass them as arguments or set TT_TARGET_ACCOUNTS in .env")
        return 2
    backends = parse_backends(args.backend) if args.backend else settings.backends
    limit = settings.tt_max_videos if args.limit is None else args.limit

    store = Store(settings)
    failures = 0
    for value in raw:
        try:
            channel = parse_channel(value)
        except ValueError as exc:
            log.error("%s", exc)
            failures += 1
            continue
        for result in collect_channel(
            store, channel, limit=limit, backends=backends, download=args.download,
            thumbnails=not args.no_thumbs, keep_raw=not args.no_raw,
        ):
            if result.error:
                failures += 1
                log.error("%s %s failed: %s", result.backend, channel.label, result.error)
            else:
                log.info(
                    "%s %s: %d videos stored (%d new), followers=%s",
                    result.backend, channel.label, result.videos, result.new, result.followers,
                )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
