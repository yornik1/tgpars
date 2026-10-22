"""Persistence helpers: upsert latest state, append a snapshot per collection."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import Account, AccountSnapshot, Video, VideoSnapshot
from .records import AccountRecord, VideoRecord

_COUNTERS = ("views", "likes", "comments", "shares", "saves")
_ACCOUNT_STATS = ("followers", "following", "total_likes", "video_count")
_VIDEO_FIELDS = (
    "title", "description", "music_title", "posted_at", "duration",
    "thumbnail_url", "media_path", *_COUNTERS,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _raw_json(raw: dict[str, Any]) -> str | None:
    if not raw:
        return None
    # default=str: yt-dlp info-dicts can hold non-JSON values (sets, callables).
    return json.dumps(raw, ensure_ascii=False, default=str)


def get_account(session: Session, platform: str, username: str) -> Account | None:
    return session.scalar(
        select(Account).where(Account.platform == platform, Account.username == username)
    )


def upsert_account(session: Session, rec: AccountRecord, *, keep_raw: bool = True) -> Account:
    now = _utcnow()
    account = get_account(session, rec.platform, rec.username)
    if account is None:
        account = Account(platform=rec.platform, username=rec.username, first_seen_at=now)
        session.add(account)
    # Only overwrite with values the backend actually reported: yt-dlp knows
    # far less about an account than TikTok-Api, and must not blank it out.
    for name in ("user_id", "sec_uid", "nickname", "bio", "verified", *_ACCOUNT_STATS):
        value = getattr(rec, name)
        if value is not None:
            setattr(account, name, value)
    account.updated_at = now

    if any(getattr(rec, name) is not None for name in _ACCOUNT_STATS):
        account.snapshots.append(
            AccountSnapshot(
                source=rec.source,
                collected_at=now,
                raw_json=_raw_json(rec.raw) if keep_raw else None,
                **{name: getattr(rec, name) for name in _ACCOUNT_STATS},
            )
        )
    return account


def upsert_video(session: Session, rec: VideoRecord, *, keep_raw: bool = True) -> tuple[Video, bool]:
    """Store a video and its counters snapshot. Returns (video, is_new)."""
    now = _utcnow()
    video = session.get(Video, rec.video_id)
    is_new = video is None
    if video is None:
        video = Video(
            video_id=rec.video_id,
            platform=rec.platform,
            username=rec.username,
            url=rec.url,
            original_description=rec.description,
            first_seen_at=now,
        )
        session.add(video)

    for name in _VIDEO_FIELDS:
        value = getattr(rec, name)
        if value is not None:
            setattr(video, name, value)
    if rec.hashtags:
        video.hashtags = ",".join(rec.hashtags)
    video.last_seen_at = now

    session.add(
        VideoSnapshot(
            video_id=rec.video_id,
            source=rec.source,
            collected_at=now,
            raw_json=_raw_json(rec.raw) if keep_raw else None,
            **{name: getattr(rec, name) for name in _COUNTERS},
        )
    )
    return video, is_new
