"""Export collected TikTok videos to CSV (latest state per video).

Usage:
    tiktokpars-export                 # all accounts → data/exports/tiktok-videos.csv
    tiktokpars-export @username -o out.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from sqlalchemy import select

from ..config import PROJECT_ROOT, load_settings
from ..db.models import Video
from ..db.session import create_db_engine, init_db, make_session_factory
from ..targets import parse_channel

COLUMNS = (
    "video_id", "platform", "username", "title", "posted_at", "views", "likes", "comments", "shares", "saves",
    "duration", "music_title", "hashtags", "description", "url", "media_path",
    "transcript_path", "transcript_source",
    "first_seen_at", "last_seen_at",
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-export", description=__doc__.split("\n")[0])
    p.add_argument("accounts", nargs="*")
    p.add_argument("-o", "--output", default=str(PROJECT_ROOT / "data/exports/tiktok-videos.csv"))
    args = p.parse_args(argv)

    settings = load_settings()
    engine = create_db_engine(settings.database_url)
    init_db(engine)
    query = select(Video).order_by(Video.username, Video.posted_at.desc())
    if args.accounts:
        query = query.where(Video.username.in_([parse_channel(a).handle for a in args.accounts]))

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with make_session_factory(engine)() as session, out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        rows = 0
        for video in session.scalars(query):
            writer.writerow([getattr(video, c) for c in COLUMNS])
            rows += 1
    print(f"{rows} videos → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
