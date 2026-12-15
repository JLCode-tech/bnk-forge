"""
Database connection and session management for BNK-Forge.
Supports SQLite for MVP with easy migration to PostgreSQL.
"""

import os
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

# Database configuration — sourced from Pydantic Settings (core.config)
# This ensures DATABASE_URL is validated and consistent with .env loading
from core.config import settings

DATABASE_URL = settings.DATABASE_URL

# Create engine with connection pooling
# PERFORMANCE OPTIMIZATION (ADR-019):
# Added explicit pool configuration to handle concurrent requests better
# For SQLite: check_same_thread=False allows usage across threads
# For PostgreSQL: uses connection pooling with proper settings
if DATABASE_URL.startswith("sqlite"):
    # SQLite doesn't support connection pooling the same way
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
        echo=False,
    )
else:
    # PostgreSQL with multi-worker-safe connection pooling:
    # 4 uvicorn * (4 + 6) + 2 celery * (2 + 4) + 1 beat * (1 + 2) = 55 max (< 100 max_connections)
    engine = create_engine(
        DATABASE_URL,
        pool_size=int(os.getenv("DB_POOL_SIZE", "4")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "6")),
        pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "1800")),
        pool_pre_ping=True,
        pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "10")),
        echo=False,
    )

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create base class for declarative models (SQLAlchemy 2.0+ style)
class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    """
    Dependency function for FastAPI to get database session.

    BE-002: Auto-rollback on exception — if the route raises any exception
    (including AppError), uncommitted changes are rolled back before the
    session is closed. This eliminates the need for manual db.rollback()
    in every except block.

    Routes should call db.commit() on success. If they don't commit and
    no exception is raised, changes are NOT auto-committed (safe default).

    Usage:
        @app.get("/endpoint")
        def my_endpoint(db: Session = Depends(get_db)):
            ...
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def get_db_context():
    """
    Context manager for database session in non-FastAPI code.
    Usage:
        with get_db_context() as db:
            result = db.query(Model).all()
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def thread_db_scope(request_db: Any = None) -> Generator[Any, None, None]:
    """Yield an isolated per-thread SQLAlchemy Session for worker-thread offloading.

    Prevents sharing a request-scoped ``Session`` across the asyncio event loop
    and worker threads. Preserves non-Session test doubles (e.g. MagicMock) in
    direct unit tests, and expires SQLite test-fixture identity maps after the
    isolated worker session closes so shared-connection tests see fresh state.
    """
    if request_db is not None and not isinstance(request_db, Session):
        yield request_db
        return
    try:
        with get_db_context() as worker_db:
            yield worker_db
    finally:
        if isinstance(request_db, Session):
            dialect = getattr(getattr(request_db, "bind", None), "dialect", None)
            if getattr(dialect, "name", None) == "sqlite":
                try:
                    request_db.expire_all()
                except Exception:
                    pass


def release_db_session(db: Any) -> None:
    """Return a read-only route's PostgreSQL Session connection before blocking remote I/O.

    Must ONLY be called by read-only route handlers (or explicit opt-in route wrappers)
    after all needed ORM attributes have been extracted to plain values — NEVER inside
    shared service helpers that may share a caller's mutating Session.
    """
    if not isinstance(db, Session) or db.new or db.dirty or db.deleted:
        return
    bind = getattr(db, "bind", None)
    dialect = getattr(bind, "dialect", None)
    if getattr(dialect, "name", None) == "sqlite":
        return
    try:
        db.expunge_all()
        db.close()
    except Exception:
        pass


def init_database():
    """
    Initialize database connection check.

    Note: Table creation is handled by Alembic migrations in entrypoint.sh
    Seeding is handled in main.py lifespan:
    - System defaults via seed_defaults()
    - Stack templates via seed_stack_templates()
    """
    # Just verify database connection is working
    db = SessionLocal()
    try:
        # Simple connection test
        db.execute(text("SELECT 1"))
    finally:
        db.close()
