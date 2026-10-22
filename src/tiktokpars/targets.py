"""Turn what a person types (``@name``, a channel URL, a video URL) into a target.

Supported platforms: TikTok and YouTube. A bare ``@name`` means TikTok unless a
platform is given; ``yt:@name`` / ``tt:@name`` force one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PLATFORMS = ("tiktok", "youtube")

_TT_PROFILE = re.compile(r"tiktok\.com/@([\w.\-]+)", re.IGNORECASE)
_TT_VIDEO = re.compile(r"tiktok\.com/@([\w.\-]+)/(?:video|photo)/(\d+)", re.IGNORECASE)
_YT_HANDLE = re.compile(r"youtube\.com/@([\w.\-]+)", re.IGNORECASE)
_YT_CHANNEL = re.compile(r"youtube\.com/channel/(UC[\w\-]{22})", re.IGNORECASE)
_YT_LEGACY = re.compile(r"youtube\.com/(?:c|user)/([\w.\-]+)", re.IGNORECASE)
_YT_VIDEO = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([\w\-]{11})", re.IGNORECASE
)
_YT_CHANNEL_ID = re.compile(r"^UC[\w\-]{22}$")


@dataclass(frozen=True)
class Channel:
    platform: str
    # TikTok username or YouTube @handle, both lowercased (case-insensitive on
    # both sites); a YouTube UC… channel id keeps its case.
    handle: str

    @property
    def url(self) -> str:
        if self.platform == "tiktok":
            return f"https://www.tiktok.com/@{self.handle}"
        if _YT_CHANNEL_ID.match(self.handle):
            return f"https://www.youtube.com/channel/{self.handle}"
        return f"https://www.youtube.com/@{self.handle}"

    @property
    def videos_url(self) -> str:
        """The listing URL yt-dlp should read (YouTube: the Videos tab, not Home)."""
        return self.url if self.platform == "tiktok" else f"{self.url}/videos"

    @property
    def label(self) -> str:
        return f"{self.platform}:@{self.handle}"


@dataclass(frozen=True)
class VideoRef:
    platform: str
    video_id: str
    url: str


def platform_of(url: str) -> str | None:
    lowered = url.lower()
    if "tiktok.com" in lowered:
        return "tiktok"
    if "youtube.com" in lowered or "youtu.be" in lowered:
        return "youtube"
    return None


def parse_video(value: str) -> VideoRef | None:
    """A single-video URL → VideoRef; anything else → None."""
    value = value.strip()
    if m := _TT_VIDEO.search(value):
        return VideoRef("tiktok", m.group(2), f"https://www.tiktok.com/@{m.group(1)}/video/{m.group(2)}")
    if m := _YT_VIDEO.search(value):
        return VideoRef("youtube", m.group(1), f"https://www.youtube.com/watch?v={m.group(1)}")
    return None


def parse_channel(value: str, platform: str | None = None) -> Channel:
    """``@name`` / ``name`` / profile or channel URL / ``yt:@name`` → Channel."""
    value = value.strip()
    prefix, sep, rest = value.partition(":")
    if sep and prefix.lower() in ("yt", "youtube", "tt", "tiktok") and not rest.startswith("//"):
        platform = "youtube" if prefix.lower() in ("yt", "youtube") else "tiktok"
        value = rest.strip()

    if m := _TT_PROFILE.search(value):
        return Channel("tiktok", m.group(1).lower())
    if m := _YT_CHANNEL.search(value):
        return Channel("youtube", m.group(1))
    if m := _YT_HANDLE.search(value) or _YT_LEGACY.search(value):
        return Channel("youtube", m.group(1).lower())
    if platform_of(value):
        raise ValueError(f"not a channel URL: {value}")

    handle = value.lstrip("@").strip("/")
    if not handle or not re.fullmatch(r"[\w.\-]+", handle):
        raise ValueError(f"cannot read a channel from {value!r}")
    platform = (platform or "tiktok").lower()
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}; expected {PLATFORMS}")
    if platform == "youtube" and _YT_CHANNEL_ID.match(handle):
        return Channel("youtube", handle)
    return Channel(platform, handle.lower())
