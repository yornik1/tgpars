"""Get the text of a TikTok / YouTube video (subtitles, or whisper.sh), optionally the mp4.

Prints JSON (one object per URL) with the transcript path, source and text.
Results are cached; the video is also stored in data/tiktok.db.

Usage:
    tiktokpars-transcript <video-url-or-id> [more…]
    tiktokpars-transcript <url> --video          # also download the mp4
    tiktokpars-transcript <url> --whisper        # ignore subtitles, run whisper.sh
    tiktokpars-transcript <url> --text           # print only the text
    tiktokpars-download <url>                    # just the mp4
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from ..backends.ytdlp_backend import readable_error
from ..config import load_settings
from ..service import Store, download, transcribe


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-transcript", description=__doc__.split("\n")[0])
    p.add_argument("videos", nargs="+", help="video URL, or a video id already in the DB")
    p.add_argument("--lang", help="preferred subtitle languages, e.g. ru,en (default TT_SUBTITLE_LANGS)")
    p.add_argument("--whisper", action="store_true", help="skip subtitles, transcribe the audio")
    p.add_argument("--refresh", action="store_true", help="ignore the cached transcript")
    p.add_argument("--video", action="store_true", help="also download the mp4")
    p.add_argument("--text", action="store_true", help="print only the transcript text")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    store = Store(load_settings())
    langs = [x.strip() for x in args.lang.split(",")] if args.lang else None
    failures = 0
    for value in args.videos:
        try:
            t = transcribe(
                store, value, langs=langs, force_whisper=args.whisper,
                refresh=args.refresh, keep_video=args.video,
            )
        except Exception as exc:  # noqa: BLE001 - report per URL, keep going
            failures += 1
            print(json.dumps({"input": value, "error": readable_error(exc)},
                             ensure_ascii=False))
            continue
        if args.text:
            print(t.text or "(no speech found)")
        else:
            print(json.dumps(t.to_dict(), ensure_ascii=False, indent=2))
    return 1 if failures else 0


def download_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tiktokpars-download", description="Download videos as mp4")
    p.add_argument("videos", nargs="+")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    store = Store(load_settings())
    failures = 0
    for value in args.videos:
        try:
            print(download(store, value))
        except Exception as exc:  # noqa: BLE001 - report per URL, keep going
            failures += 1
            print(f"error {value}: {exc}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
