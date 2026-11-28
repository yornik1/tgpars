"""Database engine / session setup for the TikTok collector."""

from __future__ import annotations

from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from tgpars.db.session import create_db_engine as _create_engine

from .models import Base

__all__ = ["create_db_engine", "init_db", "make_session_factory"]


def create_db_engine(database_url: str) -> Engine:
    """Engine shared by the web UI and the pipeline daemon (two writer processes).

    SQLite gets WAL (readers never block the writer), a 30 s busy timeout, and
    ``BEGIN IMMEDIATE`` for every transaction: the write lock is taken up front,
    so a read-then-write transaction waits for the lock instead of failing with
    SQLITE_BUSY_SNAPSHOT. This is SQLAlchemy's documented pysqlite recipe.
    """
    engine = _create_engine(database_url)
    if engine.dialect.name != "sqlite":
        return engine

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record) -> None:
        dbapi_conn.isolation_level = None  # let SQLAlchemy emit BEGIN itself
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA busy_timeout=30000")
        if database_url not in ("sqlite://", "sqlite:///:memory:"):
            cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn) -> None:
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            # create_all does not add indexes to an existing table.
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_videos_platform_username ON videos (platform, username)"
            ))
            # Columns added after the table was first created (create_all skips them).
            cols = {r[1] for r in conn.execute(text("PRAGMA table_info(pipeline_items)"))}
            if "prev_status" not in cols:
                conn.execute(text("ALTER TABLE pipeline_items ADD COLUMN prev_status VARCHAR(16)"))
            cols = {r[1] for r in conn.execute(text("PRAGMA table_info(videos)"))}
            if "availability" not in cols:
                conn.execute(text("ALTER TABLE videos ADD COLUMN availability VARCHAR(32)"))
                # Videos listed before the column existed: their snapshots kept yt-dlp's
                # «availability» (members-only YouTube videos were offered and failed).
                for value in ("subscriber_only", "premium_only", "needs_auth"):
                    conn.execute(text(
                        "UPDATE videos SET availability = :v WHERE video_id IN (SELECT video_id "
                        "FROM video_snapshots WHERE raw_json LIKE :a OR raw_json LIKE :b)"),
                        {"v": value, "a": f'%"availability": "{value}"%',
                         "b": f'%"availability":"{value}"%'})


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
