"""Open Telegram channels read from their public web page ``https://t.me/s/<channel>``.

No account, no Telethon, no API keys: the same page anyone sees in a browser. It shows
about 20 latest posts; ``?before=<msg_id>`` pages further back. Only public channels
have this page: a private channel, a group, a bot or a user gives no posts, which is
how :func:`is_open_channel` tells them apart. Closed groups are out of scope on purpose.

Posts are cached in ``tg_posts`` so a second dig on the same author does not fetch again.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from .db.models import TgPost, as_utc

log = logging.getLogger("tiktokpars.tgchannel")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TIMEOUT = 20
MAX_PAGES = 10  # ~200 posts back at most per fetch
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_BLOCK_SPLIT = re.compile(r'(?=<div class="tgme_widget_message_wrap)')
_SKIP_LINK = re.compile(r"^https?://(t\.me|telegram\.(me|org))/", re.IGNORECASE)


@dataclass
class Post:
    channel: str
    msg_id: int
    posted_at: datetime | None
    text: str
    links: list[str] = field(default_factory=list)
    views: str | None = None
    has_media: bool = False

    @property
    def url(self) -> str:
        return f"https://t.me/{self.channel}/{self.msg_id}"


def valid_name(name: str | None) -> bool:
    return bool(name and _NAME.match(name) and not name.lower().endswith("bot"))


def fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,en"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _text(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return re.sub(r"[ \t]+", " ", html_lib.unescape(fragment)).strip()


def parse_page(page: str, channel: str) -> list[Post]:
    """Posts of one ``t.me/s/`` page, oldest first (as the page lists them)."""
    posts = []
    for block in _BLOCK_SPLIT.split(page)[1:]:
        pid = re.search(r'data-post="([^"/]+)/(\d+)"', block)
        if not pid:
            continue
        when = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        body = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.DOTALL)
        text = _text(body.group(1)) if body else ""
        hrefs = re.findall(r'href="(https?://[^"]+)"', body.group(1) if body else "")
        hrefs += re.findall(r'class="tgme_widget_message_link_preview"[^>]*href="(https?://[^"]+)"', block)
        links = list(dict.fromkeys(html_lib.unescape(h) for h in hrefs if not _SKIP_LINK.match(h)))
        views = re.search(r'tgme_widget_message_views">([^<]+)<', block)
        posted = None
        if when:
            try:
                posted = as_utc(datetime.fromisoformat(when.group(1)))
            except ValueError:
                posted = None
        posts.append(Post(
            channel=channel, msg_id=int(pid.group(2)), posted_at=posted, text=text, links=links,
            views=views.group(1).strip() if views else None,
            has_media=bool(re.search(r"tgme_widget_message_(photo|video|roundvideo|document)", block)),
        ))
    return posts


def channel_info(page: str) -> dict[str, Any]:
    title = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    desc = re.search(r'class="tgme_channel_info_description">(.*?)</div>', page, re.DOTALL)
    return {"title": html_lib.unescape(title.group(1)) if title else None,
            "description": _text(desc.group(1)) if desc else None}


def is_open_channel(name: str, fetch=fetch_html) -> bool:
    """True when ``t.me/s/<name>`` shows posts (an open channel, not a user/bot/group)."""
    if not valid_name(name):
        return False
    try:
        return bool(parse_page(fetch(f"https://t.me/s/{name}"), name))
    except Exception as exc:  # noqa: BLE001 - a dead link is just "no channel"
        log.info("t.me/s/%s: %s", name, exc)
        return False


def fetch_posts(name: str, *, since: datetime | None = None, max_pages: int = MAX_PAGES,
                fetch=fetch_html) -> list[Post]:
    """Posts from the newest back to ``since`` (or ``max_pages`` pages), newest first."""
    out: dict[int, Post] = {}
    before: int | None = None
    for _ in range(max_pages):
        url = f"https://t.me/s/{name}" + (f"?before={before}" if before else "")
        page = parse_page(fetch(url), name)
        if not page:
            break
        for post in page:
            out[post.msg_id] = post
        oldest = min(page, key=lambda p: p.msg_id)
        if before is not None and oldest.msg_id >= before:
            break  # the page did not move back
        before = oldest.msg_id
        if since and oldest.posted_at and oldest.posted_at < since:
            break
        if oldest.msg_id <= 1:
            break
    return sorted(out.values(), key=lambda p: p.msg_id, reverse=True)


def store_posts(sessions, posts: list[Post]) -> None:
    with sessions() as session:
        for p in posts:
            row = session.scalar(select(TgPost).where(TgPost.channel == p.channel,
                                                      TgPost.msg_id == p.msg_id))
            if row is None:
                row = TgPost(channel=p.channel, msg_id=p.msg_id)
                session.add(row)
            row.posted_at, row.text, row.views, row.has_media = (
                p.posted_at, p.text, p.views, p.has_media)
            row.links = json.dumps(p.links, ensure_ascii=False)
            row.fetched_at = datetime.now(UTC)
        session.commit()


def _from_row(row: TgPost) -> Post:
    return Post(row.channel, row.msg_id, as_utc(row.posted_at), row.text or "",
                json.loads(row.links or "[]"), row.views, bool(row.has_media))


def posts_around(sessions, name: str, when: datetime, *, before: timedelta = timedelta(days=2),
                 after: timedelta = timedelta(days=5), fetch=fetch_html) -> list[Post]:
    """Posts of ``name`` dated in [when - before, when + after], fetched once and cached.

    The cache is used when it already reaches back past the window and was refreshed
    after the window's end (or within the last hour)."""
    when = as_utc(when) or datetime.now(UTC)
    start, end = when - before, when + after
    now = datetime.now(UTC)
    with sessions() as session:
        rows = list(session.scalars(select(TgPost).where(TgPost.channel == name)))
    oldest = min((as_utc(r.posted_at) for r in rows if r.posted_at), default=None)
    fresh = max((as_utc(r.fetched_at) for r in rows), default=None)
    covered = (oldest is not None and oldest <= start and fresh is not None
               and (fresh >= min(end, now) or fresh >= now - timedelta(hours=1)))
    if covered:
        posts = [_from_row(r) for r in rows]
    else:
        posts = fetch_posts(name, since=start, fetch=fetch)
        store_posts(sessions, posts)
    return sorted((p for p in posts if p.posted_at and start <= p.posted_at <= end),
                  key=lambda p: abs((p.posted_at - when).total_seconds()))
