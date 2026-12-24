"""SQLAlchemy engine and session helpers."""
from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import (
    APP_ENV,
    DATABASE_URL,
    DB_MAX_OVERFLOW,
    DB_POOL_RECYCLE,
    DB_POOL_SIZE,
    DB_POOL_TIMEOUT,
)


def build_engine_options(database_url: str) -> dict:
    """Build dialect-aware engine options, keeping SQLite pool defaults intact."""
    options = {
        "connect_args": {"check_same_thread": False} if database_url.startswith("sqlite:") else {},
        "pool_pre_ping": True,
        "echo": False,
    }
    if database_url.startswith("postgresql"):
        options.update(
            pool_size=DB_POOL_SIZE,
            max_overflow=DB_MAX_OVERFLOW,
            pool_timeout=DB_POOL_TIMEOUT,
            pool_recycle=DB_POOL_RECYCLE,
        )
    return options


engine = create_engine(DATABASE_URL, **build_engine_options(DATABASE_URL))
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create tables automatically only for development and tests.

    Production schema changes are applied explicitly with Alembic during deployment,
    before the new application version is started.
    """
    from . import models  # noqa: F401

    if APP_ENV != "production":
        Base.metadata.create_all(bind=engine)
        if DATABASE_URL.startswith("sqlite:"):
            # create_all never alters an existing dev SQLite table. Apply the
            # additive stream control column in place so local dev databases
            # created before 0012 keep working; production uses Alembic.
            with engine.begin() as conn:
                columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(stream_sessions)")}
                if columns and "allow_control" not in columns:
                    conn.exec_driver_sql(
                        "ALTER TABLE stream_sessions ADD COLUMN allow_control BOOLEAN NOT NULL DEFAULT 0"
                    )
