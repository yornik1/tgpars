"""Backend-neutral records plus the normalisers that build them.

The libraries describe the same objects with different shapes: yt-dlp uses its
generic info-dict (``view_count``, ``timestamp``...) for both TikTok and
YouTube, TikTok-Api returns TikTok's own web JSON (``stats.playCount``,
``createTime``...). Every field a source can leave out stays ``None`` rather
than ``0``, so "unknown" is never confused with "zero views".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .targets import Channel, parse_channel

_HASHTAG_RE = re.compile(r"#(\w+)", re.UNICODE)


@dataclass
class AccountRecord:
    username: str
    source: str
    platform: str = "tiktok"
    user_id: str | None = None
    sec_uid: str | None = None
    nickname: str | None = None
    bio: str | None = None
    verified: bool | None = None
    followers: int | None = None
    following: int | None = None
    total_likes: int | None = None
    video_count: int | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class VideoRecord:
    video_id: str
    username: str
    source: str
    url: str
    platform: str = "tiktok"
    title: str | None = None
    description: str | None = None
    posted_at: datetime | None = None
    duration: int | None = None
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    music_title: str | None = None
    hashtags: list[str] = field(default_factory=list)
    thumbnail_url: str | None = None
    media_path: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def normalize_username(value: str) -> str:
    """TikTok ``@name`` / ``name`` / profile URL → bare lowercase name."""
    return parse_channel(value, "tiktok").handle


def video_url(platform: str, username: str, video_id: str) -> str:
    if platform == "youtube":
        return f"https://www.youtube.com/watch?v={video_id}"
    return f"https://www.tiktok.com/@{username}/video/{video_id}"


def _int(value: Any) -> int | None:
    """TikTok sometimes sends counters as strings ("12345"); missing stays None."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ts(value: Any) -> datetime | None:
    seconds = _int(value)
    if not seconds:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC)


def _upload_date(value: Any) -> datetime | None:
    """yt-dlp's ``upload_date`` (``YYYYMMDD``) when no exact timestamp is known."""
    if not value or len(str(value)) != 8:
        return None
    try:
        return datetime.strptime(str(value), "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def _str(value: Any) -> str | None:
    return None if value in (None, "") else str(value)


def hashtags_from_text(text: str | None) -> list[str]:
    if not text:
        return []
    return _dedupe(tag.lower() for tag in _HASHTAG_RE.findall(text))


def _dedupe(items) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        if item:
            seen.setdefault(item, None)
    return list(seen)


def _best_thumbnail(info: dict[str, Any], platform: str, video_id: str) -> str | None:
    if platform == "youtube":
        # Stable public URL; yt-dlp's flat listing only carries small variants.
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = [t for t in info.get("thumbnails") or [] if t.get("url")]
    return thumbs[-1]["url"] if thumbs else None


# --- yt-dlp (TikTok and YouTube) -------------------------------------------


def channel_of_ytdlp_video(info: dict[str, Any]) -> Channel | None:
    """Which channel a single-video info-dict belongs to (for videos not in the DB)."""
    platform = "youtube" if "youtube" in (info.get("extractor_key") or "").lower() else "tiktok"
    if platform == "tiktok":
        name = info.get("uploader") or info.get("channel")
    else:
        name = info.get("uploader_id") or info.get("channel_id")
    return parse_channel(name, platform) if name else None


def video_from_ytdlp(info: dict[str, Any], channel: Channel) -> VideoRecord:
    platform = channel.platform
    video_id = str(info["id"])
    description = info.get("description")
    title = info.get("title")
    if platform == "tiktok":
        # TikTok has no title: yt-dlp fills it with a truncated caption.
        description = description or title
        title = None
    return VideoRecord(
        video_id=video_id,
        username=channel.handle,
        source="ytdlp",
        platform=platform,
        url=info.get("webpage_url") or video_url(platform, channel.handle, video_id),
        title=title,
        description=description,
        posted_at=_ts(info.get("timestamp")) or _upload_date(info.get("upload_date")),
        duration=_int(info.get("duration")),
        views=_int(info.get("view_count")),
        likes=_int(info.get("like_count")),
        comments=_int(info.get("comment_count")),
        shares=_int(info.get("repost_count")),
        saves=_int(info.get("save_count")),
        music_title=info.get("track"),
        hashtags=hashtags_from_text(description) or [t.lower() for t in info.get("tags") or []],
        thumbnail_url=_best_thumbnail(info, platform, video_id),
        raw=info,
    )


def account_from_ytdlp(
    channel: Channel, playlist: dict[str, Any], first_video: dict[str, Any] | None
) -> AccountRecord:
    raw = {k: v for k, v in playlist.items() if k != "entries"}
    if channel.platform == "youtube":
        # The channel page itself carries name, description and subscriber count.
        return AccountRecord(
            username=channel.handle,
            source="ytdlp",
            platform="youtube",
            user_id=_str(playlist.get("channel_id")),
            nickname=playlist.get("channel") or playlist.get("uploader"),
            bio=playlist.get("description"),
            verified=playlist.get("channel_is_verified"),
            followers=_int(playlist.get("channel_follower_count")),
            raw=raw,
        )
    # TikTok via yt-dlp has no profile endpoint; what it knows comes from the videos.
    first = first_video or {}
    return AccountRecord(
        username=channel.handle,
        source="ytdlp",
        platform="tiktok",
        user_id=_str(first.get("uploader_id")),
        sec_uid=_str(first.get("channel_id") or playlist.get("id")),
        nickname=first.get("channel"),
        followers=_int(first.get("channel_follower_count")),
        raw=raw,
    )


# --- TikTok-Api -------------------------------------------------------------


def video_from_tiktokapi(data: dict[str, Any], fallback_username: str) -> VideoRecord:
    author = data.get("author") or {}
    username = normalize_username(author.get("uniqueId") or fallback_username)
    video_id = str(data["id"])
    # statsV2 carries the same counters as strings and survives when stats is 0'd.
    stats = {**(data.get("stats") or {}), **(data.get("statsV2") or {})}
    description = data.get("desc")
    tags = [t.get("hashtagName") for t in data.get("textExtra") or []]
    tags += [c.get("title") for c in data.get("challenges") or []]
    video = data.get("video") or {}
    return VideoRecord(
        video_id=video_id,
        username=username,
        source="tiktokapi",
        platform="tiktok",
        url=video_url("tiktok", username, video_id),
        description=description,
        posted_at=_ts(data.get("createTime")),
        duration=_int(video.get("duration")),
        views=_int(stats.get("playCount")),
        likes=_int(stats.get("diggCount")),
        comments=_int(stats.get("commentCount")),
        shares=_int(stats.get("shareCount")),
        saves=_int(stats.get("collectCount")),
        music_title=(data.get("music") or {}).get("title"),
        hashtags=_dedupe(t.lower() for t in tags if t) or hashtags_from_text(description),
        thumbnail_url=video.get("cover") or video.get("originCover"),
        raw=data,
    )


def account_from_tiktokapi(username: str, info: dict[str, Any]) -> AccountRecord:
    user_info = info.get("userInfo") or info
    user = user_info.get("user") or {}
    stats = {**(user_info.get("stats") or {}), **(user_info.get("statsV2") or {})}
    return AccountRecord(
        username=normalize_username(user.get("uniqueId") or username),
        source="tiktokapi",
        platform="tiktok",
        user_id=_str(user.get("id")),
        sec_uid=_str(user.get("secUid")),
        nickname=user.get("nickname"),
        bio=user.get("signature"),
        verified=user.get("verified"),
        followers=_int(stats.get("followerCount")),
        following=_int(stats.get("followingCount")),
        total_likes=_int(stats.get("heartCount") or stats.get("heart")),
        video_count=_int(stats.get("videoCount")),
        raw=info,
    )
