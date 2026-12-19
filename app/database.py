from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker, DeclarativeBase, Session
from app.config import settings


class Base(DeclarativeBase):
    """Declarative base for all database models."""
    pass


def configure_sqlite_connection(dbapi_connection, connection_record=None) -> None:
    """Enable WAL mode and safer concurrency settings on SQLite connections."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


# Engine — database connection
db_url = settings.database_url
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)

engine = create_engine(
    db_url,
    connect_args={"check_same_thread": False} if "sqlite" in db_url else {},
    echo=settings.debug,
)

if db_url.startswith("sqlite"):
    event.listen(engine, "connect", configure_sqlite_connection)


# Session factory
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


def get_db():
    """
    FastAPI dependency — database session per request.

    Usage:
        @app.get("/items")
        def read_items(db: Session = Depends(get_db)):
            ...
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """
    Create all tables.
    Note: Use Alembic migrations in production.
    """
    # Import models so Base.metadata knows about them
    from app.models import user, meter, search  # noqa
    Base.metadata.create_all(bind=engine)


def cleanup_expired_records(
    db: Session | None = None,
    *,
    cache_ttl_minutes: int | None = None,
    max_history_rows: int = 10000,
) -> dict:
    """Prune expired CachedBill rows and keep only the newest SearchHistory rows."""
    from app.models.search import CachedBill, SearchHistory

    owns_session = db is None
    if owns_session:
        db = SessionLocal()

    ttl = settings.cache_ttl_minutes if cache_ttl_minutes is None else cache_ttl_minutes
    max_rows = max(1, int(max_history_rows))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=ttl)

    try:
        deleted_cached = db.query(CachedBill)\
            .filter(CachedBill.fetched_at < cutoff)\
            .delete(synchronize_session=False)

        keep_ids = db.query(SearchHistory.id)\
            .order_by(SearchHistory.searched_at.desc(), SearchHistory.id.desc())\
            .limit(max_rows)\
            .subquery()

        deleted_history = db.query(SearchHistory)\
            .filter(~SearchHistory.id.in_(select(keep_ids.c.id)))\
            .delete(synchronize_session=False)

        db.commit()
        return {
            "deleted_cached_bills": deleted_cached,
            "deleted_history_rows": deleted_history,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if owns_session:
            db.close()
