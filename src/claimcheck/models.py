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
# plan (target = Channel.id): a strong model picks which videos are worth processing first.
# rank (target = Video.id): a strong model weighs the takes of one video and orders them.
JOB_KINDS = ("list", "plan", "extract", "rank", "check")
JOB_STATUSES = ("queued", "running", "done", "failed", "canceled")
# Claim.origin: own = the speaker's own assertion or his stance on a piece of news;
# news = he is only reading/retelling news or someone else's words (never fact-checked as his take).
ORIGINS = ("own", "news")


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
    # set by the plan job: 1 = process first; null = not recommended
    plan_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # none | queued | running | done | failed  (the rank job for this video)
    rank_status: Mapped[str] = mapped_column(String(16), default="none")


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
    origin: Mapped[str] = mapped_column(String(8), default="own")
    # for a stance on news: one sentence saying which news he is reacting to
    news_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    # set by the rank job, all 0..1: weight = how much it matters to a viewer (money, decisions,
    # reach in the video); suspicion = how likely it is wrong or unfounded; priority = check order.
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    suspicion: Mapped[float | None] = mapped_column(Float, nullable=True)
    priority: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    rank_reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # one short phrase
    key_take: Mapped[bool] = mapped_column(Boolean, default=False)  # in the video's top list
    status: Mapped[str] = mapped_column(String(16), default="unchecked", index=True)
    verdict_note: Mapped[str | None] = mapped_column(Text, nullable=True)  # 1-2 sentences, why this outcome
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    claim_id: Mapped[int] = mapped_column(ForeignKey("claims.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # web_page (opened and quoted) | web_snippet (search result only) | own_archive | price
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
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    progress: Mapped[str | None] = mapped_column(String(64), nullable=True)  # e.g. "6/16"
    est_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)  # estimate made at enqueue
    est_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # running totals, updated by the worker after every LLM call of this job
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)


class LLMCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(16))  # reader | checker | planner | writer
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


class Setting(Base):
    """Small key/value store. Known keys: "paused" = "1" stops the worker from taking new jobs."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


def _add_missing_columns(engine) -> None:
    """create_all never alters an existing table: add columns that newer code expects."""
    from sqlalchemy import inspect
    from sqlalchemy.schema import CreateColumn

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = str(CreateColumn(col).compile(engine)).replace(" NOT NULL", "")
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if default is not None:
                    literal = int(default) if isinstance(default, bool) else default
                    ddl += f" DEFAULT {literal!r}"
                conn.exec_driver_sql(f"ALTER TABLE {table.name} ADD COLUMN {ddl}")


def make_sessions(path: Path | None = None) -> sessionmaker:
    """Create the file and tables if missing; return a session factory."""
    target = path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{target}", connect_args={"timeout": 30})
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    return sessionmaker(engine, expire_on_commit=False)
