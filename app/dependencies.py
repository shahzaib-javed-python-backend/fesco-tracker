import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import extract, func
from sqlalchemy.orm import Session

from app.config import is_valid_reference_no, mask_reference, settings
from app.database import cleanup_expired_records
from app.models.search import CachedBill, SearchHistory
from app.services.fesco_client import (
    InvalidReferenceError,
    PitcCaptchaError,
    PitcParseError,
    PitcUnreachableError,
    SUPPORTED_DISCOS,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

VALID_DISCOS = frozenset(SUPPORTED_DISCOS)

limiter = Limiter(key_func=get_remote_address)

_cache_metrics_lock = threading.Lock()
cache_metrics = {"hits": 0, "misses": 0}


def record_cache_hit() -> None:
    with _cache_metrics_lock:
        _cache_metrics_counter("hits")


def record_cache_miss() -> None:
    with _cache_metrics_lock:
        _cache_metrics_counter("misses")


def _cache_metrics_counter(key: str) -> None:
    cache_metrics[key] += 1


def get_cache_metrics() -> dict:
    with _cache_metrics_lock:
        hits = cache_metrics["hits"]
        misses = cache_metrics["misses"]
    total = hits + misses
    return {
        "hits": hits,
        "misses": misses,
        "total": total,
        "hit_rate": round(hits / total, 4) if total else 0.0,
    }


def reset_cache_metrics() -> None:
    with _cache_metrics_lock:
        cache_metrics["hits"] = 0
        cache_metrics["misses"] = 0


def require_public_history() -> None:
    if not settings.public_history_enabled:
        raise HTTPException(status_code=403, detail="Public search history is disabled")


def validate_inputs(ref_no: str, disco: str = "fesco") -> tuple:
    """Validate reference number and disco."""
    if not is_valid_reference_no(ref_no):
        raise HTTPException(
            status_code=400,
            detail="Invalid reference number — exactly 14 digits required"
        )
    disco = disco.lower()
    if disco not in VALID_DISCOS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid DISCO. Allowed: {', '.join(sorted(VALID_DISCOS))}"
        )
    return ref_no, disco


def get_history_from_db(db: Session, ref_no: str, disco: str) -> list:
    rows = db.query(
        SearchHistory.searched_at,
        SearchHistory.units,
        SearchHistory.grand_total,
    ).filter(
        SearchHistory.reference_no == ref_no,
        SearchHistory.disco == disco,
        SearchHistory.searched_at.isnot(None),
    ).order_by(SearchHistory.searched_at.asc()).all()

    if not rows:
        return []

    history_dict = {}
    for searched_at, units, grand_total in rows:
        month_key = searched_at.strftime("%b%y")
        history_dict[month_key] = {
            "month": month_key,
            "units": units or 0,
            "bill": grand_total or 0,
            "payment": grand_total or 0
        }

    return list(history_dict.values())


def get_units_stats_from_db(db: Session, ref_no: str, disco: str) -> dict:
    """Compute unit stats with SQL aggregation on the latest row per month."""
    year_expr = extract("year", SearchHistory.searched_at)
    month_expr = extract("month", SearchHistory.searched_at)
    month_rows = db.query(
        year_expr.label("year"),
        month_expr.label("month"),
        func.max(SearchHistory.id).label("max_id"),
    ).filter(
        SearchHistory.reference_no == ref_no,
        SearchHistory.disco == disco,
        SearchHistory.searched_at.isnot(None),
    ).group_by(year_expr, month_expr).subquery()

    units_col = func.coalesce(SearchHistory.units, 0)
    avg_units, max_units, min_units, total_months, total_units = db.query(
        func.avg(units_col),
        func.max(units_col),
        func.min(units_col),
        func.count(SearchHistory.id),
        func.sum(units_col),
    ).join(month_rows, SearchHistory.id == month_rows.c.max_id).one()

    if not total_months:
        return {
            "average_units": 0.0,
            "max_units": 0,
            "min_units": 0,
            "total_months": 0,
            "total_units": 0,
        }

    return {
        "average_units": round(float(avg_units or 0), 2),
        "max_units": int(max_units or 0),
        "min_units": int(min_units or 0),
        "total_months": int(total_months),
        "total_units": int(total_units or 0),
    }


def _fetch_bill(ref_no: str, disco: str) -> dict:
    # Resolve through app.main so existing monkeypatch points stay valid.
    from app import main as main_module
    return main_module.get_bill_by_reference(ref_no, disco=disco)


def _run_throttled_cleanup(db: Session) -> None:
    try:
        cleanup_expired_records(db=db)
    except Exception:
        logger.warning("Expired-record cleanup failed", exc_info=True)


def _add_history(db: Session, ref_no: str, disco: str, bill: dict) -> None:
    db.add(
        SearchHistory(
            reference_no=ref_no,
            disco=disco,
            consumer_name=bill.get("name"),
            units=bill.get("current_units"),
            grand_total=bill.get("grand_total"),
        )
    )


def store_bill_data(
    db: Session,
    ref_no: str,
    disco: str,
    bill: dict,
    *,
    record_history: bool = False,
) -> None:
    """Store a parsed/fetched bill in cache and optionally record search history."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = now + timedelta(minutes=settings.cache_ttl_minutes)
    payload = json.dumps(bill, default=str)
    cached = db.query(CachedBill.id).filter(
        CachedBill.reference_no == ref_no,
        CachedBill.disco == disco,
    ).order_by(CachedBill.expires_at.desc()).first()
    try:
        if cached is not None:
            db.query(CachedBill)\
                .filter(CachedBill.id == cached[0])\
                .update(
                    {
                        CachedBill.bill_data: payload,
                        CachedBill.fetched_at: now,
                        CachedBill.expires_at: expires_at,
                    },
                    synchronize_session=False,
                )
        else:
            db.add(CachedBill(
                reference_no=ref_no,
                disco=disco,
                bill_data=payload,
                fetched_at=now,
                expires_at=expires_at,
            ))
        if record_history:
            _add_history(db, ref_no, disco, bill)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "bill_persist_failed",
            extra={
                "ref": mask_reference(ref_no),
                "disco": disco,
                "status": "db_error",
            },
        )
        raise
    _run_throttled_cleanup(db)


def get_bill_data(
    db: Session,
    ref_no: str,
    disco: str,
    *,
    record_history: bool = False,
) -> dict:
    cached = db.query(
        CachedBill.id,
        CachedBill.bill_data,
        CachedBill.fetched_at,
        CachedBill.expires_at,
    ).filter(
        CachedBill.reference_no == ref_no,
        CachedBill.disco == disco,
    ).order_by(CachedBill.expires_at.desc()).first()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cached_id = cached_bill_data = cached_fetched_at = cached_expires_at = None
    if cached:
        cached_id, cached_bill_data, cached_fetched_at, cached_expires_at = cached
        expires_at = cached_expires_at
        if expires_at is None and cached_fetched_at is not None:
            expires_at = cached_fetched_at + timedelta(minutes=settings.cache_ttl_minutes)
        if expires_at is not None and expires_at > now:
            try:
                cached_bill = json.loads(cached_bill_data or "{}")
            except (TypeError, ValueError):
                cached_bill = {}
            if cached_bill and (
                settings.demo_mode or not cached_bill.get("is_demo", False)
            ):
                record_cache_hit()
                logger.info(
                    "bill_cache_hit",
                    extra={
                        "ref": mask_reference(ref_no),
                        "disco": disco,
                        "status": "cached",
                    },
                )
                if record_history:
                    try:
                        _add_history(db, ref_no, disco, cached_bill)
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise
                return cached_bill

    record_cache_miss()
    logger.info(
        "bill_cache_miss",
        extra={"ref": mask_reference(ref_no), "disco": disco, "status": "miss"},
    )
    start = time.perf_counter()
    try:
        bill = _fetch_bill(ref_no, disco)
    except PitcUnreachableError:
        logger.warning(
            "bill_fetch_failed",
            extra={
                "ref": mask_reference(ref_no),
                "disco": disco,
                "status": "upstream_unreachable",
                "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            },
        )
        raise HTTPException(status_code=503, detail="Unable to connect to the PITC server")
    except PitcCaptchaError:
        raise HTTPException(status_code=503, detail="PITC requires a CAPTCHA — live bill cannot be fetched right now")
    except PitcParseError:
        raise HTTPException(status_code=502, detail="Could not parse the PITC bill page")
    except InvalidReferenceError:
        raise HTTPException(status_code=404, detail="Reference number not found")
    if not bill:
        raise HTTPException(status_code=404, detail="Reference number not found")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires_at = now + timedelta(minutes=settings.cache_ttl_minutes)
    payload = json.dumps(bill, default=str)
    try:
        if cached_id is not None:
            db.query(CachedBill)\
                .filter(CachedBill.id == cached_id)\
                .update(
                    {
                        CachedBill.bill_data: payload,
                        CachedBill.fetched_at: now,
                        CachedBill.expires_at: expires_at,
                    },
                    synchronize_session=False,
                )
        else:
            db.add(CachedBill(
                reference_no=ref_no,
                disco=disco,
                bill_data=payload,
                fetched_at=now,
                expires_at=expires_at,
            ))
        if record_history:
            _add_history(db, ref_no, disco, bill)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "bill_persist_failed",
            extra={
                "ref": mask_reference(ref_no),
                "disco": disco,
                "status": "db_error",
            },
        )
        raise

    logger.info(
        "bill_fetch_complete",
        extra={
            "ref": mask_reference(ref_no),
            "disco": disco,
            "status": "fetched",
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
        },
    )
    _run_throttled_cleanup(db)
    return bill
