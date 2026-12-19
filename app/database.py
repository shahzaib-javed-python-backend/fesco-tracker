from datetime import datetime, timedelta, timezone
import logging
import threading
import time

from sqlalchemy import and_, create_engine, event, inspect, or_, select, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase, Session
from app.config import settings

logger = logging.getLogger(__name__)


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
    """FastAPI dependency — database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_schema_upgrades() -> None:
    """Add new optional columns/indexes on existing databases safely."""
    from app.models.search import CachedBill, SearchHistory

    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        if "cached_bills" in tables:
            columns = {col["name"] for col in inspector.get_columns("cached_bills")}
            if "expires_at" not in columns:
                with engine.begin() as conn:
                    conn.execute(
                        text("ALTER TABLE cached_bills ADD COLUMN expires_at DATETIME")
                    )
        for model in (SearchHistory, CachedBill):
            if model.__tablename__ in tables:
                for index in model.__table__.indexes:
                    index.create(bind=engine, checkfirst=True)
    except Exception as e:  # pragma: no cover - defensive startup guard
        logger.warning("Schema upgrade check failed: %s", e)


SCHEMA_VERSION = 2


def _record_schema_version() -> None:
    """Create the lightweight schema_meta table and store the current version."""
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_meta ("
                "key VARCHAR(64) PRIMARY KEY, "
                "value VARCHAR(255) NOT NULL)"
            ))
            stored = conn.execute(
                text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
            ).scalar()
            if stored is None:
                conn.execute(
                    text(
                        "INSERT INTO schema_meta (key, value) "
                        "VALUES ('schema_version', :version)"
                    ),
                    {"version": str(SCHEMA_VERSION)},
                )
            elif str(stored) != str(SCHEMA_VERSION):
                conn.execute(
                    text(
                        "UPDATE schema_meta SET value = :version "
                        "WHERE key = 'schema_version'"
                    ),
                    {"version": str(SCHEMA_VERSION)},
                )
    except Exception as e:  # pragma: no cover - defensive startup guard
        logger.warning("Schema version tracking failed: %s", e)


def get_schema_version(db: Session | None = None) -> int:
    """Return the stored schema version, falling back to the code constant."""
    owns_session = db is None
    if owns_session:
        db = SessionLocal()
    try:
        value = db.execute(
            text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        ).scalar()
        return int(value) if value is not None else SCHEMA_VERSION
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return SCHEMA_VERSION
    finally:
        if owns_session:
            db.close()


def init_db():
    """Create all tables. Use Alembic migrations in production."""
    from app.models import user, meter, search  # noqa
    Base.metadata.create_all(bind=engine)
    _ensure_schema_upgrades()
    _record_schema_version()


CLEANUP_MIN_INTERVAL_SECONDS = 300
_cleanup_lock = threading.Lock()
_last_cleanup_monotonic: float | None = None


def cleanup_expired_records(
    db: Session | None = None,
    *,
    cache_ttl_minutes: int | None = None,
    max_history_rows: int = 10000,
    force: bool = False,
    min_interval_seconds: int = CLEANUP_MIN_INTERVAL_SECONDS,
) -> dict:
    """Prune expired CachedBill rows and keep only the newest SearchHistory rows.

    Runs at most once per ``min_interval_seconds`` unless ``force=True``.
    """
    global _last_cleanup_monotonic
    from app.models.search import CachedBill, SearchHistory

    now_monotonic = time.monotonic()
    with _cleanup_lock:
        interval = max(0, int(min_interval_seconds))
        if (
            not force
            and _last_cleanup_monotonic is not None
            and now_monotonic - _last_cleanup_monotonic < interval
        ):
            return {"deleted_cached_bills": 0, "deleted_history_rows": 0}
        _last_cleanup_monotonic = now_monotonic

    owns_session = db is None
    if owns_session:
        db = SessionLocal()

    ttl = settings.cache_ttl_minutes if cache_ttl_minutes is None else cache_ttl_minutes
    max_rows = max(1, int(max_history_rows))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(minutes=ttl)

    try:
        deleted_cached = db.query(CachedBill).filter(
            or_(
                CachedBill.expires_at <= now,
                and_(
                    CachedBill.expires_at.is_(None),
                    CachedBill.fetched_at < cutoff,
                ),
            )
        ).delete(synchronize_session=False)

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
