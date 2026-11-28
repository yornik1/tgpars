"""yt-dlp backend: list a channel's videos (TikTok or YouTube), optionally download.

yt-dlp needs no session. On TikTok it knows little about the account itself (no
follower/like totals), but per-video counters and downloads are reliable.
Listings are read "flat" (one request per page of ~30 videos instead of one per
video). TikTok's flat feed still has every counter, date and cover; YouTube's
has titles, views and durations, but no exact upload dates or likes. When TikTok starts refusing anonymous listings, set
TT_COOKIES_FILE or TT_COOKIES_FROM_BROWSER=chrome.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db.models import CLOSED_AVAILABILITY
from ..records import AccountRecord, VideoRecord, account_from_ytdlp, video_from_ytdlp
from ..targets import Channel, parse_channel

log = logging.getLogger("tiktokpars.ytdlp")


class _Logger:
    """Route yt-dlp's chatter into logging instead of stdout.

    Keeps the last error: with ``ignoreerrors`` yt-dlp returns None instead of
    raising, and the error text is the only clue to what went wrong.
    """

    last_error: str | None = None

    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug] "):
            log.debug(msg)

    def info(self, msg: str) -> None:
        log.debug(msg)

    def warning(self, msg: str) -> None:
        log.warning(msg)

    def error(self, msg: str) -> None:
        self.last_error = msg.removeprefix("ERROR: ")
        log.error(msg)


def ydl_options(settings: Settings, **extra: Any) -> dict[str, Any]:
    """Options shared by every yt-dlp call (listing, download, subtitles)."""
    opts: dict[str, Any] = {
        "logger": _Logger(),
        "quiet": True,
        "noprogress": True,
        "sleep_interval_requests": settings.ytdlp_sleep_seconds,
    }
    if settings.proxy:
        opts["proxy"] = settings.proxy
    if settings.cookies_file:
        opts["cookiefile"] = settings.cookies_file
    if settings.ytdlp_cookies_from_browser:
        opts["cookiesfrombrowser"] = (settings.ytdlp_cookies_from_browser,)
    opts.update(extra)
    return opts


# H.264 mp4 up to 1080p, so it plays in every browser and editor. TikTok's
# best formats are HEVC (bytevc1), which Firefox and many tools cannot play;
# its H.264 tops out at 720p. "download" is TikTok's watermarked copy. YouTube
# needs ffmpeg to merge its separate video+audio streams.
DOWNLOAD_FORMAT = {
    "format": (
        "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]"
        "/b[vcodec^=h264][format_id!=download]/b[vcodec^=avc1]"
        "/bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"
    ),
    "merge_output_format": "mp4",
}


def media_template(settings: Settings) -> str:
    return str(Path(settings.media_dir) / "%(extractor_key)s" / "%(id)s.%(ext)s")


# Info-dict keys that are bulky and useless once collected: signed CDN URLs
# that expire within hours, request headers and session cookies.
_RAW_DROP = ("formats", "thumbnails", "http_headers", "cookies", "requested_downloads",
             "requested_subtitles", "subtitles", "automatic_captions", "url")


def slim(info: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in info.items() if k not in _RAW_DROP and not k.startswith("_")}


# TikTok now and then answers a profile request with a bot-check page that has
# no user data ("Unable to extract secondary user ID"); a retry a few seconds
# later, with the challenge cookie yt-dlp just solved, usually goes through.
LISTING_ATTEMPTS = 3
RETRY_DELAY_S = 4.0

# YouTube's "Sign in to confirm you're not a bot" is a block on the IP, not on the
# request: a newer yt-dlp or another player client does not help. In practice the
# IP is a VPN or cloud server (e.g. a WireGuard tunnel to Oracle Cloud).
YOUTUBE_BOT_HINT = (
    "YouTube blocks this IP as a bot (usually a VPN or a cloud/datacenter IP). "
    "Run it with the VPN off, or set TT_PROXY to a home/residential proxy. "
    "TT_COOKIES_FILE / TT_COOKIES_FROM_BROWSER also work, but tie the requests to a Google account."
)


def readable_error(exc: BaseException) -> str:
    """One line for a failed call, with the cause spelled out when it is a known block."""
    text = f"{type(exc).__name__}: {exc}"
    if "not a bot" in str(exc):
        return f"{YOUTUBE_BOT_HINT} [{text}]"
    return text


class ListingError(RuntimeError):
    """A channel listing came back empty; the message says why, in plain words."""


def listing_error(channel: Channel, detail: str | None) -> str:
    detail = detail or "no details from yt-dlp"
    if channel.platform == "tiktok" and ("secondary user ID" in detail or "private" in detail):
        hint = (
            "TikTok answered with its bot-check page instead of the profile "
            f"({LISTING_ATTEMPTS} attempts). Usually temporary: try again in a minute. If it "
            "keeps happening, set TT_COOKIES_FILE (cookies from a logged-in browser). "
            "If the account really is private, it cannot be read."
        )
    elif "not a bot" in detail:
        hint = YOUTUBE_BOT_HINT
    elif "does not exist" in detail or "404" in detail or "Unable to find" in detail:
        hint = "The channel was not found: check the name."
    else:
        hint = "The listing came back empty."
    return f"{channel.label}: {hint} [yt-dlp: {detail}]"


def fetch_account(
    settings: Settings, account: str | Channel, *, limit: int, download: bool = False,
    sec_uid: str | None = None,
) -> tuple[AccountRecord, list[VideoRecord]]:
    """List a channel. ``sec_uid``: TikTok's stable account id, if already known.

    The TikTok profile page is where the bot check bites; ``tiktokuser:<secUid>``
    skips it and goes straight to the video feed, so a known secUid is tried
    first and the @name page is the fallback (also covers a stale secUid).
    """
    import yt_dlp

    channel = account if isinstance(account, Channel) else parse_channel(account)
    extra: dict[str, Any] = {
        "skip_download": not download,
        "ignoreerrors": True,  # one broken video must not abort the whole channel
        "outtmpl": media_template(settings),
        **DOWNLOAD_FORMAT,
    }
    if limit:
        extra["playlistend"] = limit
    if not download:
        # One feed request instead of one page per video: TikTok's feed already
        # carries every counter and the cover (30 videos: ~1 s instead of ~60 s).
        extra["extract_flat"] = "in_playlist"

    sources = [channel.videos_url]
    if channel.platform == "tiktok" and sec_uid:
        sources.insert(0, f"tiktokuser:{sec_uid}")

    logger = _Logger()
    with yt_dlp.YoutubeDL(ydl_options(settings, logger=logger, **extra)) as ydl:
        playlist = None
        for url in sources:
            for attempt in range(LISTING_ATTEMPTS):
                playlist = ydl.extract_info(url, download=download)
                if playlist:
                    break
                if attempt + 1 < LISTING_ATTEMPTS:
                    log.info("%s: empty listing via %s (%s), retrying",
                             channel.label, url, logger.last_error)
                    time.sleep(RETRY_DELAY_S * (attempt + 1))
            if playlist:
                break
        if not playlist:
            raise ListingError(listing_error(channel, logger.last_error))

        entries = [e for e in playlist.get("entries") or [] if e]
        closed = [e for e in entries if e.get("availability") in CLOSED_AVAILABILITY]
        if closed:  # members-only / paid / private: we never offer what cannot be watched
            log.info("%s: %d closed videos left out (%s)", channel.label, len(closed),
                     ", ".join(sorted({str(e.get("availability")) for e in closed})))
            entries = [e for e in entries if e.get("availability") not in CLOSED_AVAILABILITY]
        videos: list[VideoRecord] = []
        for entry in entries:
            rec = video_from_ytdlp(entry, channel)
            if download:
                rec.media_path = downloaded_path(ydl, entry)
            rec.raw = slim(entry)
            videos.append(rec)

    account_rec = account_from_ytdlp(channel, playlist, entries[0] if entries else None)
    log.info("ytdlp %s: %d videos", channel.label, len(videos))
    return account_rec, videos


def downloaded_path(ydl, entry: dict[str, Any]) -> str | None:
    for item in entry.get("requested_downloads") or []:
        if item.get("filepath") and Path(item["filepath"]).exists():
            return item["filepath"]
    path = Path(ydl.prepare_filename(entry))
    return str(path) if path.exists() else None
