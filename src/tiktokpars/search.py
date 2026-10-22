"""Find videos by topic, without storing them in the database.

- YouTube: yt-dlp's built-in search (keyless, full metadata: date, views, likes).
- TikTok: TikTok-Api's own search and hashtag feeds. TikTok has no keyless search
  that works (yt-dlp has none, search engines block or captcha), so this needs
  TT_MS_TOKEN / TT_COOKIES_FILE. Without it, discover video URLs elsewhere (e.g.
  the assistant's web search) and pass them to ``enrich_urls``.
- Any platform: ``enrich_urls`` turns video links into full records via yt-dlp.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from .backends.ytdlp_backend import slim, ydl_options
from .config import Settings
from .records import VideoRecord, channel_of_ytdlp_video, video_from_tiktokapi, video_from_ytdlp
from .targets import parse_video

log = logging.getLogger("tiktokpars.search")


def since_days(days: int | None) -> datetime | None:
    return datetime.now(UTC) - timedelta(days=days) if days else None


def _recent(videos: Iterable[VideoRecord], since: datetime | None) -> list[VideoRecord]:
    """Keep videos posted after ``since``; undated ones are kept (date unknown)."""
    return [v for v in videos if since is None or v.posted_at is None or v.posted_at >= since]


def _record(info: dict[str, Any]) -> VideoRecord | None:
    channel = channel_of_ytdlp_video(info)
    if channel is None:
        return None
    rec = video_from_ytdlp(info, channel)
    rec.raw = slim(info)
    return rec


# --- YouTube -----------------------------------------------------------------


def search_youtube(
    settings: Settings, query: str, *, limit: int = 20, days: int | None = None,
    newest_first: bool = False,
) -> list[VideoRecord]:
    """YouTube search via yt-dlp. ``newest_first`` uses upload-date order."""
    import yt_dlp

    prefix = "ytsearchdate" if newest_first else "ytsearch"
    # Ask for more than needed when filtering by date: relevance order mixes years.
    fetch = limit * 3 if days and not newest_first else limit
    # A flat search is one request but has no dates/likes; full metadata is then
    # fetched per video in parallel (yt-dlp's own full search goes one by one).
    opts = ydl_options(settings, skip_download=True, extract_flat="in_playlist")
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(f"{prefix}{fetch}:{query}", download=False) or {}
    ids = [e["id"] for e in result.get("entries") or [] if e and e.get("id")]
    records = {r.video_id: r for r in enrich_urls(
        settings, [f"https://www.youtube.com/watch?v={i}" for i in ids], workers=8)}
    ordered = [records[i] for i in ids if i in records]  # keep search-rank order
    return _recent(ordered, since_days(days))[:limit]


# --- any video URLs ------------------------------------------------------------


def enrich_urls(settings: Settings, urls: Iterable[str], *, workers: int = 6) -> list[VideoRecord]:
    """Full metadata for given video links (TikTok or YouTube), in parallel."""
    import yt_dlp

    seen: dict[str, str] = {}
    for url in urls:
        ref = parse_video(url)
        if ref and ref.video_id not in seen:
            seen[ref.video_id] = ref.url

    def one(url: str) -> VideoRecord | None:
        opts = ydl_options(settings, skip_download=True)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001 - a deleted/private video must not stop the batch
            log.warning("skip %s: %s", url, exc)
            return None
        return _record(info) if info else None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [r for r in pool.map(one, seen.values()) if r]


# --- TikTok (TikTok-Api) -------------------------------------------------------


async def _tiktok_native(
    settings: Settings, query: str | None, hashtags: list[str], limit: int
) -> list[VideoRecord]:
    from TikTokApi import TikTokApi
    from TikTokApi.exceptions import EmptyResponseException, InvalidResponseException

    from .backends.tiktokapi_backend import BLOCKED_HINT, BlockedError, _session_kwargs

    found: dict[str, VideoRecord] = {}
    async with TikTokApi() as api:
        await api.create_sessions(**_session_kwargs(settings))
        feeds = []
        if query:
            feeds.append(("search", api.search.search_type(query, "item", count=limit)))
        for tag in hashtags:
            feeds.append((f"#{tag}", api.hashtag(name=tag.lstrip("#")).videos(count=limit)))
        for label, feed in feeds:
            try:
                async for video in feed:
                    rec = video_from_tiktokapi(video.as_dict, "unknown")
                    found.setdefault(rec.video_id, rec)
            except (EmptyResponseException, InvalidResponseException, KeyError) as exc:
                raise BlockedError(BLOCKED_HINT.format(username=label)) from exc
    return list(found.values())


def search_tiktok(
    settings: Settings, query: str | None = None, *, hashtags: Iterable[str] = (),
    limit: int = 20, days: int | None = None,
) -> list[VideoRecord]:
    """TikTok keyword search and/or hashtag feeds via TikTok-Api (needs msToken)."""
    if not (settings.ms_token or settings.cookies_file):
        raise RuntimeError(
            "TikTok search needs a TikTok session: set TT_MS_TOKEN (or TT_COOKIES_FILE) in "
            "the tgpars .env. Without it, find video links another way and use enrich_urls / "
            "`tiktokpars-search urls …`."
        )
    records = asyncio.run(_tiktok_native(settings, query, list(hashtags), limit))
    records = _recent(records, since_days(days))
    records.sort(key=lambda v: v.views or 0, reverse=True)
    return records[:limit]


def as_dict(rec: VideoRecord, transcript: str | None = None) -> dict[str, Any]:
    return {
        "platform": rec.platform,
        "video_id": rec.video_id,
        "url": rec.url,
        "author": rec.username,
        "title": rec.title,
        "description": rec.description,
        "posted_at": rec.posted_at.date().isoformat() if rec.posted_at else None,
        "duration": rec.duration,
        "views": rec.views,
        "likes": rec.likes,
        "comments": rec.comments,
        "shares": rec.shares,
        "hashtags": rec.hashtags,
        **({"transcript": transcript} if transcript is not None else {}),
    }
