"""Authors: one person behind a TikTok / YouTube channel and an open Telegram channel.

The dig asks :func:`telegram_for` "does the author of this video have an open
Telegram channel?". The answer comes from the channel's own bio, read without a login:

* TikTok: the profile page's ``bioLink`` and ``signature`` (bio text);
* YouTube: links and description on the channel page (redirect URLs decoded);
* a bio link that is a link hub (Linktree, Taplink, a personal page…) is opened once
  and searched for ``t.me/…`` too — authors often hide Telegram one click deeper.

Bots (``…bot``), invite links (``t.me/+…``, closed) and non-channels are dropped; every
candidate is checked on ``t.me/s/<name>`` to be an open channel. The result (or "none")
is kept in ``authors`` / ``author_channels``; "none" is re-checked after ``RECHECK``.
A link can also be set by hand (:func:`link`), which always wins.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

from sqlalchemy import func, select

from . import tgchannel
from .db.models import Author, AuthorChannel, as_utc

log = logging.getLogger("tiktokpars.authors")

RECHECK = timedelta(days=14)
_TG = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?![A-Za-z0-9_/])",
                 re.IGNORECASE)
_URL = re.compile(r"https?://[^\s\"'<>\\]+")


def tg_names(text: str) -> list[str]:
    """Open-channel-looking Telegram names in a text (no bots, no invite links)."""
    out = []
    for m in _TG.finditer(unquote(text or "")):
        name = m.group(1)
        if name.lower() in ("joinchat", "share", "addstickers", "proxy", "iv") or not tgchannel.valid_name(name):
            continue
        if name not in out:
            out.append(name)
    return out


def _json_field(page: str, key: str) -> str | None:
    pattern = '"' + re.escape(key) + r'":("(?:[^"\\]|\\.)*"|\{[^{}]*\})'
    m = re.search(pattern, page)
    if not m:
        return None
    try:
        value = json.loads(m.group(1))
    except ValueError:
        return None
    return value.get("link") if isinstance(value, dict) else value


def bio_links(platform: str, username: str, fetch=tgchannel.fetch_html) -> tuple[str, list[str]]:
    """(bio text, links in the bio) of a TikTok or YouTube channel, read from its page."""
    if platform == "tiktok":
        page = fetch(f"https://www.tiktok.com/@{username}")
        bio = _json_field(page, "signature") or ""
        link = _json_field(page, "bioLink")
        return bio, [link] if link else []
    if platform == "youtube":
        page = unquote(fetch(f"https://www.youtube.com/@{username}/about"))
        desc = _json_field(page, "description") or ""
        links = [u for u in _URL.findall(page) if "youtube.com" not in u and "google" not in u
                 and "ytimg" not in u and "gstatic" not in u]
        return desc, list(dict.fromkeys(links))[:20]
    return "", []


def discover_telegram(platform: str, username: str, fetch=tgchannel.fetch_html,
                      check=tgchannel.is_open_channel) -> tuple[str, str, str] | None:
    """(telegram name, source, via) found from the bio, or None."""
    try:
        bio, links = bio_links(platform, username, fetch=fetch)
    except Exception as exc:  # noqa: BLE001 - a blocked page = nothing found this time
        log.info("bio of %s:@%s: %s", platform, username, exc)
        return None
    for name in tg_names(" ".join([bio, *links])):
        if check(name, fetch=fetch):
            return name, "bio", links[0] if links else "bio"
    for link in links:  # one hop into a link hub
        if _TG.search(link):
            continue
        try:
            page = fetch(link)
        except Exception as exc:  # noqa: BLE001
            log.info("link hub %s: %s", link, exc)
            continue
        for name in tg_names(page):
            if check(name, fetch=fetch):
                return name, "hub", link
    return None


# --- storage -----------------------------------------------------------------------


def _channel(session, platform: str, username: str) -> AuthorChannel | None:
    return session.scalar(select(AuthorChannel).where(
        AuthorChannel.platform == platform, func.lower(AuthorChannel.username) == username.lower()))


def ensure_author(session, platform: str, username: str) -> Author:
    """The author owning this channel, created on first sight (named after it)."""
    row = _channel(session, platform, username)
    if row is not None:
        return session.get(Author, row.author_id)
    author = Author(name=f"@{username}")
    session.add(author)
    session.flush()
    session.add(AuthorChannel(author_id=author.id, platform=platform, username=username, source="self"))
    session.flush()
    return author


def channels_of(session, author_id: int) -> list[AuthorChannel]:
    return list(session.scalars(select(AuthorChannel).where(AuthorChannel.author_id == author_id)
                                .order_by(AuthorChannel.id)))


def link(sessions, platform: str, username: str, tg_name: str | None, source: str = "manual",
         via: str | None = None) -> None:
    """Attach (or with ``tg_name=None`` detach) the author's Telegram channel."""
    with sessions() as session:
        author = ensure_author(session, platform, username)
        for row in channels_of(session, author.id):
            if row.platform == "telegram":
                session.delete(row)
        session.flush()
        if tg_name:
            other = _channel(session, "telegram", tg_name)
            if other is not None:
                session.delete(other)
                session.flush()
            session.add(AuthorChannel(author_id=author.id, platform="telegram", username=tg_name,
                                      source=source, via=via))
        author.tg_checked_at = datetime.now(UTC)
        session.commit()


def telegram_for(sessions, platform: str, username: str, *, refresh: bool = False,
                 fetch=tgchannel.fetch_html, check=tgchannel.is_open_channel) -> str | None:
    """The author's open Telegram channel, from the cache or found in the bio now."""
    if platform == "telegram":
        return username
    with sessions() as session:
        author = ensure_author(session, platform, username)
        session.commit()
        tg = next((c.username for c in channels_of(session, author.id) if c.platform == "telegram"), None)
        checked = as_utc(author.tg_checked_at)
    if tg or (not refresh and checked and checked > datetime.now(UTC) - RECHECK):
        return tg
    found = discover_telegram(platform, username, fetch=fetch, check=check)
    if found:
        name, source, via = found
        link(sessions, platform, username, name, source=source, via=via)
        log.info("author %s:@%s -> t.me/%s (%s)", platform, username, name, source)
        return name
    with sessions() as session:
        author = ensure_author(session, platform, username)
        author.tg_checked_at = datetime.now(UTC)
        session.commit()
    return None


def author_json(sessions, platform: str, username: str) -> dict:
    with sessions() as session:
        author = ensure_author(session, platform, username)
        session.commit()
        return {"id": author.id, "name": author.name,
                "tg_checked_at": as_utc(author.tg_checked_at).isoformat() if author.tg_checked_at else None,
                "channels": [{"platform": c.platform, "username": c.username, "source": c.source,
                              "via": c.via} for c in channels_of(session, author.id)]}
