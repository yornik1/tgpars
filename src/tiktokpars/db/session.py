"""Database engine / session setup for the TikTok collector."""

from __future__ import annotations

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from tgpars.db.session import create_db_engine

from .models import Base

__all__ = ["create_db_engine", "init_db", "make_session_factory"]


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(engine)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
