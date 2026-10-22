"""TikTok-Api backend (davidteather/TikTok-Api): a real browser session via Playwright.

Gives full account stats (followers, total likes, video count) and TikTok's own
JSON per video. It is the more fragile of the two: TikTok fingerprints the
browser, so a missing ``TT_MS_TOKEN`` or a datacenter IP often ends in empty
responses. It does not download videos; use the ytdlp backend for that.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

from ..config import Settings
from ..records import AccountRecord, VideoRecord, account_from_tiktokapi, video_from_tiktokapi
from ..targets import Channel, parse_channel

log = logging.getLogger("tiktokpars.tiktokapi")

# TikTok-Api pages user videos in batches of ~30; "0 = everything" is capped
# here so a huge account cannot hang a run forever.
MAX_VIDEOS_WHEN_UNLIMITED = 2000


def playwright_proxy(url: str) -> dict[str, str]:
    """``http://user:pass@host:port`` → Playwright's ProxySettings dict."""
    parts = urlsplit(url)
    proxy = {"server": f"{parts.scheme}://{parts.hostname}:{parts.port}"}
    if parts.username:
        proxy["username"] = parts.username
        proxy["password"] = parts.password or ""
    return proxy


class BlockedError(RuntimeError):
    """TikTok answered with empty data: the session was flagged as a bot."""


BLOCKED_HINT = (
    "TikTok returned empty data for @{username}: the browser session was flagged as a bot. "
    "Put the msToken cookie from a browser logged in to tiktok.com into TT_MS_TOKEN "
    "(or export cookies to TT_COOKIES_FILE); if it persists, set TT_PROXY to a "
    "residential proxy or try TT_HEADLESS=0 / TT_BROWSER=webkit."
)


def load_tiktok_cookies(path: str) -> dict[str, str]:
    """Read tiktok.com cookies from a Netscape cookies.txt file as {name: value}."""
    from http.cookiejar import MozillaCookieJar

    jar = MozillaCookieJar(path)
    jar.load(ignore_discard=True, ignore_expires=True)
    return {c.name: c.value for c in jar if c.domain.lstrip(".").endswith("tiktok.com")}


def _session_kwargs(settings: Settings) -> dict[str, Any]:
    cookies = load_tiktok_cookies(settings.cookies_file) if settings.cookies_file else {}
    ms_token = settings.ms_token or cookies.get("msToken", "")
    kwargs: dict[str, Any] = {
        "num_sessions": 1,
        "sleep_after": 3,
        "headless": settings.headless,
        "browser": settings.browser,
        "ms_tokens": [ms_token] if ms_token else None,
    }
    if cookies:
        kwargs["cookies"] = [cookies]
    if settings.proxy:
        kwargs["proxies"] = [playwright_proxy(settings.proxy)]
    return kwargs


async def fetch_account_async(
    settings: Settings, account: str | Channel, *, limit: int
) -> tuple[AccountRecord, list[VideoRecord]]:
    from TikTokApi import TikTokApi
    from TikTokApi.exceptions import EmptyResponseException

    channel = account if isinstance(account, Channel) else parse_channel(account, "tiktok")
    if channel.platform != "tiktok":
        raise ValueError("tiktokapi backend is TikTok-only; use ytdlp for YouTube")
    username = channel.handle
    async with TikTokApi() as api:
        await api.create_sessions(**_session_kwargs(settings))
        user = api.user(username)
        try:
            info = await user.info()
        except KeyError as exc:
            # TikTok-Api indexes userInfo.user.id, which is missing when blocked.
            raise BlockedError(BLOCKED_HINT.format(username=username)) from exc
        account_rec = account_from_tiktokapi(username, info)

        videos: list[VideoRecord] = []
        count = limit or MAX_VIDEOS_WHEN_UNLIMITED
        try:
            async for video in user.videos(count=count):
                videos.append(video_from_tiktokapi(video.as_dict, username))
                if len(videos) >= count:
                    break
        except EmptyResponseException as exc:
            raise BlockedError(BLOCKED_HINT.format(username=username)) from exc

    log.info("tiktokapi @%s: %d videos", username, len(videos))
    return account_rec, videos


def fetch_account(
    settings: Settings, account: str | Channel, *, limit: int, download: bool = False
) -> tuple[AccountRecord, list[VideoRecord]]:
    if download:
        log.warning("tiktokapi backend does not download videos; use --backend ytdlp")
    return asyncio.run(fetch_account_async(settings, account, limit=limit))
