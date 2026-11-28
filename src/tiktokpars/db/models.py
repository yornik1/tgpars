"""SQLAlchemy ORM models for the video collector (separate DB from tgpars).

Same idea as tgpars: keep what we saw. ``Video``/``Account`` hold the latest
known state; every collection run also appends a ``*Snapshot`` row per backend,
so view/like growth can be followed over time and the backends compared on the
same video.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite gives naive datetimes back: they are UTC. Aware values are converted."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# yt-dlp ``availability`` values of videos we cannot watch without paying or logging in.
CLOSED_AVAILABILITY = frozenset({"subscriber_only", "premium_only", "needs_auth", "private"})


def open_video():
    """SQL condition: the video is public (not members-only/paid/private)."""
    return Video.availability.is_(None)


def iso_utc(value: datetime | None) -> str | None:
    value = as_utc(value)
    return value.isoformat() if value is not None else None


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    # The same handle can exist on TikTok and on YouTube.
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_platform_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(16), default="tiktok")
    username: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sec_uid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    nickname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    followers: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    following: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_likes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    snapshots: Mapped[list[AccountSnapshot]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    source: Mapped[str] = mapped_column(String(16))
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    followers: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    following: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_likes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    account: Mapped[Account] = relationship(back_populates="snapshots")


class Video(Base):
    __tablename__ = "videos"

    # TikTok (19 digits) and YouTube (11 chars) ids never collide.
    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), default="tiktok", index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(String(255))

    title: Mapped[str | None] = mapped_column(Text, nullable=True)  # YouTube only
    # original_description preserves the first caption we saw; description is current.
    original_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    hashtags: Mapped[str | None] = mapped_column(Text, nullable=True)  # comma-separated
    music_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Position in the channel's latest listing (0 = newest). YouTube's fast
    # listing has no dates, so this is what keeps those videos in order.
    channel_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Set when the video is closed to us (members-only, paid, private): never offered,
    # listed or queued anywhere. None = an ordinary public video.
    availability: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Latest known counters (from whichever backend reported most recently).
    views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    likes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    comments: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    saves: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # TikTok cover URLs are signed and expire within hours, hence the local copy.
    thumbnail_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Local mp4 / transcript files, if made (kept even if the video is deleted).
    media_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    transcript_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # e.g. "subtitles:en", "auto:ru", "whisper:large-v3-turbo"
    transcript_source: Mapped[str | None] = mapped_column(String(64), nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    snapshots: Mapped[list[VideoSnapshot]] = relationship(
        back_populates="video", cascade="all, delete-orphan"
    )


class VideoSnapshot(Base):
    __tablename__ = "video_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.video_id"), index=True)
    source: Mapped[str] = mapped_column(String(16), index=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    likes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    comments: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    shares: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    saves: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    video: Mapped[Video] = relationship(back_populates="snapshots")


# --- distill pipeline (the "useful video" feed) --------------------------------
# No foreign keys to ``videos`` on purpose: SQLite does not enforce them here and
# ``service._forget`` cleans these rows itself (pipeline rows stay as "removed"
# so a forgotten video is not re-queued by the next discover).


class WatchedChannel(Base):
    """A channel the person put "in the feed" -- the ONLY source for discover."""

    __tablename__ = "watched_channels"
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_watched_platform_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(16))
    username: Mapped[str] = mapped_column(String(64))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # How many latest videos to take when the channel is added (and per discover).
    backlog_n: Mapped[int] = mapped_column(Integer, default=5)
    last_discover_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PipelineItem(Base):
    """One video at one stage of the pipeline (a queue row)."""

    __tablename__ = "pipeline_items"
    __table_args__ = (
        UniqueConstraint("video_id", "stage", name="uq_pipeline_video_stage"),
        Index("ix_pipeline_claim", "stage", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(String(32), index=True)
    # transcribe | triage | distill | dig | poc
    stage: Mapped[str] = mapped_column(String(16))
    # queued | running | done | error | removed | skipped
    status: Mapped[str] = mapped_column(String(16), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    bypass_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    # Status before «удалить», so «вернуть» does not redo finished work.
    prev_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    # Error text or a human reason ("дневной лимит", "короткий текст").
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Analysis(Base):
    """LLM output for a video: triage, distill (the card), dig report or PoC result."""

    __tablename__ = "analyses"
    __table_args__ = (UniqueConstraint("video_id", "kind", name="uq_analysis_video_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # triage | distill | dig | poc
    model: Mapped[str | None] = mapped_column(String(32), nullable=True)
    json: Mapped[str] = mapped_column(Text)
    useful: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    headline: Mapped[str | None] = mapped_column(Text, nullable=True)
    cluster_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # float32 bytes
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class LLMCall(Base):
    """Ledger: exactly one row per ``claude -p`` call, successful or not."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    video_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    stage: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(32))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_create: Mapped[int] = mapped_column(Integer, default=0)
    cache_read: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)  # list-price equivalent
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class QuotaSnapshot(Base):
    """Subscription usage seen in a call's ``rate_limit_event`` (0..1)."""

    __tablename__ = "quota_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    five_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    seven_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    five_hour_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    seven_day_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(8))  # up|down|star|poc|trash|done|todo
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class NotifyLog(Base):
    """Anti-spam: a notification key is sent at most once."""

    __tablename__ = "notify_log"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class PipelineSetting(Base):
    """Key/value settings and runtime marks (threshold, limits, heartbeat)."""

    __tablename__ = "pipeline_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class ProfileStat(Base):
    """Long-term 👍/👎 signal per card category."""

    __tablename__ = "profile_stats"

    category: Mapped[str] = mapped_column(String(32), primary_key=True)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    dislikes: Mapped[int] = mapped_column(Integer, default=0)


class ScoutCandidate(Base):
    """«Разведка»: a channel that is not in the feed yet, found by web search or added
    by hand, with a cheap trial score from a few of its latest videos.

    The trial cards are ``Analysis`` rows of kind ``scout`` (never ``distill``), so
    they stay out of the feed; the channel's listed videos live in ``videos`` as usual.
    """

    __tablename__ = "scout_candidates"
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_scout_platform_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(16), default="tiktok")
    username: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), default="search")  # search | manual
    query: Mapped[str | None] = mapped_column(Text, nullable=True)  # what the search looked for
    why: Mapped[str | None] = mapped_column(Text, nullable=True)  # why the search picked it
    # new -> queued -> running -> done | error; hidden / watched are the person's choice.
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    listed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    posts_30d: Mapped[int | None] = mapped_column(Integer, nullable=True)
    median_views: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    er: Mapped[float | None] = mapped_column(Float, nullable=True)  # median engagement rate
    last_post_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sample_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avg_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    good_n: Mapped[int | None] = mapped_column(Integer, nullable=True)  # trial cards >= 7
    best_video_id: Mapped[str | None] = mapped_column(String(32), nullable=True)

    found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Author(Base):
    """One person behind several channels (TikTok, YouTube, an open Telegram channel).

    ``tg_checked_at`` = when the bio links were last searched for a Telegram channel,
    so a channel without one is not fetched again on every dig.
    """

    __tablename__ = "authors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))
    tg_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AuthorChannel(Base):
    """A channel of an author; ``source`` says how the link was found."""

    __tablename__ = "author_channels"
    __table_args__ = (UniqueConstraint("platform", "username", name="uq_author_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16))  # tiktok | youtube | telegram
    username: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), default="self")  # self | bio | hub | manual
    via: Mapped[str | None] = mapped_column(Text, nullable=True)  # the page the link came from
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class TgPost(Base):
    """A post of an open Telegram channel, read from its public web page (t.me/s/…)."""

    __tablename__ = "tg_posts"
    __table_args__ = (UniqueConstraint("channel", "msg_id", name="uq_tg_post"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(64), index=True)
    msg_id: Mapped[int] = mapped_column(Integer)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    links: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of URLs
    views: Mapped[str | None] = mapped_column(String(16), nullable=True)  # as shown: "2.4K"
    has_media: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
