"""claimcheck tables. Own SQLite file (data/claimcheck.db), separate from tiktok.db.

This file is the contract between the worker (writes) and the web UI (reads, inserts jobs).
The web never calls the pipeline directly: it inserts a Job row and the worker picks it up.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = PROJECT_ROOT / "data" / "claimcheck.db"

# Claim.type
TYPES = ("prediction", "fact", "self_reference", "opinion")
# Claim.status. unchecked -> queued -> checking -> one of the outcomes.
# pending = prediction whose due date has not come; unverified = checked, no sources found.
STATUSES = ("unchecked", "queued", "checking", "confirmed", "refuted", "contradiction",
            "unfalsifiable", "pending", "unverified")
OUTCOMES = STATUSES[3:]
# Job.kind: list (target = channel url), extract (target = Video.id), check (target = Claim.id)
JOB_KINDS = ("list", "extract", "check")
JOB_STATUSES = ("queued", "running", "done", "failed")


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Channel(Base):
    __tablename__ = "channels"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)  # "yt:@Cryptofriends"
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Video(Base):
    __tablename__ = "videos"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # "yt:TxaEs32JnuM"
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)  # seconds
    views: Mapped[int | None] = mapped_column(Integer, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    position: Mapped[int] = mapped_column(Integer, default=0)  # order in the channel listing, 0 = newest
    transcript_path: Mapped[str | None] = mapped_column(Text, nullable=True)  # .srt, set when text is ready
    # none | queued | running | done | failed
    extract_status: Mapped[str] = mapped_column(String(16), default="none")
    extract_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    chunks_total: Mapped[int] = mapped_column(Integer, default=0)
    chunks_done: Mapped[int] = mapped_column(Integer, default=0)


class Claim(Base):
    __tablename__ = "claims"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), index=True)
    t_start: Mapped[int] = mapped_column(Integer)  # seconds from the start of the video
    quote: Mapped[str] = mapped_column(Text)  # verbatim from the transcript, validated by code
    text: Mapped[str] = mapped_column(Text)  # the claim restated as one standalone sentence
    type: Mapped[str] = mapped_column(String(16))
    topic: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    due: Mapped[str | None] = mapped_column(String(32), nullable=True)  # ISO date or null
    checkable: Mapped[bool] = mapped_column(Boolean, default=False)
    how_to_check: Mapped[str | None] = mapped_column(Text, nullable=True)
    repeats: Mapped[int] = mapped_column(Integer, default=1)  # how many times said in this video
    status: Mapped[str] = mapped_column(String(16), default="unchecked", index=True)
    verdict_note: Mapped[str | None] = mapped_column(Text, nullable=True)  # 1-2 sentences, why this outcome
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(ForeignKey("claims.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # web | own_archive | price
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    target: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class LLMCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(16))  # reader | judge | writer
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


def make_sessions(path: Path | None = None) -> sessionmaker:
    """Create the file and tables if missing; return a session factory."""
    target = path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{target}", connect_args={"timeout": 30})
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)
