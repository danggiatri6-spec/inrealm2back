"""PostgreSQL digest-scoped coordination for blob writers and collectors.

The lock lives on a dedicated AUTOCOMMIT connection, never on a request
Session connection: ORM commits may return their connection to the pool.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from typing import Iterator

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.engine import Engine

from ..database import engine as default_engine

LOCK_TIMEOUT = "5s"


class DigestLockUnavailable(RuntimeError):
    """The shared digest lock could not be acquired within the bounded wait."""


def _sqlstate(exc: BaseException) -> str | None:
    original = getattr(exc, "orig", exc)
    return getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)


@contextmanager
def digest_lock(
    sha256: str,
    *,
    db_engine: Engine = default_engine,
) -> Iterator[None]:
    """Serialize all operations for one digest until the context exits.

    PostgreSQL uses a session-level advisory lock and holds the exact
    dedicated connection until the matching unlock completes. Other dialects
    deliberately run without distributed coordination and are suitable only
    for local tests/development, never for a multi-worker production collector.
    """
    if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
        raise ValueError("Invalid SHA-256 digest")

    if db_engine.dialect.name != "postgresql":
        yield
        return

    try:
        connection = db_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        )
    except SQLAlchemyTimeoutError as exc:
        raise DigestLockUnavailable("Timed out waiting for a database connection for digest lock") from exc

    try:
        connection.execute(
            text("SELECT set_config('lock_timeout', :timeout, false)"),
            {"timeout": LOCK_TIMEOUT},
        )
        connection.execute(
            text("SELECT pg_advisory_lock(hashtextextended(:digest, 0))"),
            {"digest": sha256},
        )
    except BaseException as exc:
        # Acquisition may have succeeded server-side even if the response was
        # lost. Never return an uncertain session to the pool with a live lock.
        try:
            connection.invalidate()
        finally:
            connection.close()
        if isinstance(exc, SQLAlchemyTimeoutError) or _sqlstate(exc) == "55P03":
            raise DigestLockUnavailable("Timed out waiting for the digest lock") from exc
        raise

    try:
        yield
    finally:
        try:
            unlocked = connection.execute(
                text("SELECT pg_advisory_unlock(hashtextextended(:digest, 0))"),
                {"digest": sha256},
            ).scalar_one()
            if not unlocked:
                raise RuntimeError("PostgreSQL digest advisory lock was not held at unlock")
        except BaseException:
            # If unlock cannot be confirmed, discard the physical connection;
            # PostgreSQL releases its session locks when that connection closes.
            connection.invalidate()
            raise
        finally:
            connection.close()


@contextmanager
def digest_locks(
    digests: list[str] | tuple[str, ...] | set[str],
    *,
    db_engine: Engine = default_engine,
) -> Iterator[None]:
    """Acquire multiple digest locks in deterministic order on a single dedicated connection.

    Using one AUTOCOMMIT connection avoids exhausting the SQLAlchemy connection pool
    when a scene pack/bundle imports many unique assets at once.
    """
    ordered = sorted(set(digests))
    if not ordered:
        yield
        return

    for sha256 in ordered:
        if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
            raise ValueError("Invalid SHA-256 digest")

    if db_engine.dialect.name != "postgresql":
        yield
        return

    try:
        connection = db_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        )
    except SQLAlchemyTimeoutError as exc:
        raise DigestLockUnavailable("Timed out waiting for a database connection for digest lock") from exc

    acquired: list[str] = []
    try:
        connection.execute(
            text("SELECT set_config('lock_timeout', :timeout, false)"),
            {"timeout": LOCK_TIMEOUT},
        )
        for sha256 in ordered:
            connection.execute(
                text("SELECT pg_advisory_lock(hashtextextended(:digest, 0))"),
                {"digest": sha256},
            )
            acquired.append(sha256)
    except BaseException as exc:
        try:
            connection.invalidate()
        finally:
            connection.close()
        if isinstance(exc, SQLAlchemyTimeoutError) or _sqlstate(exc) == "55P03":
            raise DigestLockUnavailable("Timed out waiting for the digest lock") from exc
        raise

    try:
        yield
    finally:
        try:
            for sha256 in reversed(acquired):
                unlocked = connection.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:digest, 0))"),
                    {"digest": sha256},
                ).scalar_one()
                if not unlocked:
                    raise RuntimeError("PostgreSQL digest advisory lock was not held at unlock")
        except BaseException:
            connection.invalidate()
            raise
        finally:
            connection.close()
