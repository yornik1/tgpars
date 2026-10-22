"""Search videos by topic and build research dossiers (TikTok / YouTube).

Usage:
    tiktokpars-search youtube "claude code" [--days 30] [--limit 20] [--newest]
    tiktokpars-search tiktok "claude code" [--hashtag claudecode]   # needs TT_MS_TOKEN
    tiktokpars-search urls <video-url> [<video-url>…]               # stats for given links
        add --json for machine output, --transcribe N for texts of the top N

    tiktokpars-research channel @user | yt:@handle [--limit 30] [--transcribe 5]
    tiktokpars-research topic "claude code" [--platform youtube,tiktok] [--url …] [--days 30]

Dossiers are written to data/tiktok/reports/research-*.md and printed.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys

from ..config import load_settings
from ..media import get_transcript
from ..research import MAX_WHISPER_SECONDS, research_channel, research_topic, save
from ..search import as_dict, enrich_urls, search_tiktok, search_youtube
from ..service import Store
from ..targets import parse_channel


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def search_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-search", description="Find videos by topic")
    p.add_argument("source", choices=["youtube", "tiktok", "urls"])
    p.add_argument("terms", nargs="+", help="search query, or video URLs for 'urls'")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--days", type=int, default=None, help="only videos from the last N days")
    p.add_argument("--newest", action="store_true", help="YouTube: newest first, not relevance")
    p.add_argument("--hashtag", action="append", default=[], help="TikTok hashtag feed (repeatable)")
    p.add_argument("--transcribe", type=int, default=0, metavar="N", help="add texts of the top N by views")
    p.add_argument("--json", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    settings = load_settings()

    query = " ".join(args.terms)
    try:
        if args.source == "youtube":
            videos = search_youtube(settings, query, limit=args.limit, days=args.days,
                                    newest_first=args.newest)
        elif args.source == "tiktok":
            videos = search_tiktok(settings, query, hashtags=args.hashtag, limit=args.limit,
                                   days=args.days)
        else:
            videos = enrich_urls(settings, args.terms)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: print a readable error
        print(f"error: {exc}", file=sys.stderr)
        return 1

    videos.sort(key=lambda v: v.views or 0, reverse=True)
    texts: dict[str, str] = {}
    for v in videos[: args.transcribe]:
        try:
            texts[v.video_id] = get_transcript(
                settings, v.url, max_whisper_seconds=MAX_WHISPER_SECONDS).text
        except Exception as exc:  # noqa: BLE001 - keep the other results
            print(f"warning: no transcript for {v.url}: {exc}", file=sys.stderr)

    if args.json:
        print(json.dumps([as_dict(v, texts.get(v.video_id)) for v in videos], ensure_ascii=False, indent=2))
    else:
        for v in videos:
            d = as_dict(v)
            caption = (d["title"] or d["description"] or "").replace("\n", " ")[:80]
            print(f"{d['posted_at'] or '????-??-??'}  {d['views'] or 0:>10,}  @{d['author']:<20} {caption}  {d['url']}")
            if v.video_id in texts:
                print("    " + (texts[v.video_id][:400].replace("\n", " ") or "(no speech)"))
    return 0


def research_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-research", description="Build a research dossier")
    sub = p.add_subparsers(dest="mode", required=True)
    ch = sub.add_parser("channel", help="one TikTok / YouTube channel")
    ch.add_argument("channel")
    ch.add_argument("--limit", type=int, default=30)
    ch.add_argument("--transcribe", type=int, default=5, metavar="N")
    tp = sub.add_parser("topic", help="a topic across platforms")
    tp.add_argument("query")
    tp.add_argument("--platform", default="youtube", help="youtube, tiktok or youtube,tiktok")
    tp.add_argument("--url", action="append", default=[], help="extra video URLs (repeatable)")
    tp.add_argument("--urls-file", help="file with one video URL per line")
    tp.add_argument("--hashtag", action="append", default=[])
    tp.add_argument("--limit", type=int, default=20)
    tp.add_argument("--days", type=int, default=30, help="0 = any time")
    tp.add_argument("--transcribe", type=int, default=5, metavar="N")
    for sp in (ch, tp):
        sp.add_argument("--quiet", action="store_true", help="print only the dossier path")
        sp.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    settings = load_settings()

    try:
        if args.mode == "channel":
            channel = parse_channel(args.channel)
            dossier = research_channel(Store(settings), channel, limit=args.limit,
                                       transcribe_top=args.transcribe)
            slug = f"{channel.platform}-{channel.handle}"
        else:
            urls = list(args.url)
            if args.urls_file:
                with open(args.urls_file, encoding="utf-8") as f:
                    urls += [line.strip() for line in f if line.strip()]
            platforms = [x.strip() for x in args.platform.split(",") if x.strip()]
            dossier = research_topic(
                settings, args.query, platforms=platforms, urls=urls, hashtags=args.hashtag,
                limit=args.limit, days=args.days or None, transcribe_top=args.transcribe,
            )
            slug = "topic-" + (re.sub(r"[^\w]+", "-", args.query.lower()).strip("-")[:40] or "query")
    except Exception as exc:  # noqa: BLE001 - CLI boundary: print a readable error
        print(f"error: {exc}", file=sys.stderr)
        return 1

    path = save(settings, dossier, slug)
    if not args.quiet:
        print(path.read_text(encoding="utf-8"))
    print(f"dossier: {path}", file=sys.stderr if not args.quiet else sys.stdout)
    return 0
