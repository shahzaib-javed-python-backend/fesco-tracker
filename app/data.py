import logging
import time
from copy import deepcopy

from sqlalchemy.orm import Session

from app.config import mask_reference, settings
from app.models.search import SearchHistory
from app.services.fesco_client import (
    PitcClientError,
    PitcParseError,
    SUPPORTED_DISCOS,
    fetch_bill_html,
    parse_bill_html,
)

logger = logging.getLogger(__name__)


def get_search_history_page(
    db: Session,
    *,
    limit: int = 20,
    before_id: int | None = None,
) -> dict:
    """Return a cursor-paginated page of search history (newest id first)."""
    page_limit = min(max(1, int(limit)), 100)
    query = db.query(
        SearchHistory.id,
        SearchHistory.reference_no,
        SearchHistory.disco,
        SearchHistory.consumer_name,
        SearchHistory.units,
        SearchHistory.grand_total,
        SearchHistory.searched_at,
    )
    if before_id is not None:
        query = query.filter(SearchHistory.id < before_id)

    rows = query.order_by(SearchHistory.id.desc()).limit(page_limit + 1).all()
    has_more = len(rows) > page_limit
    page_rows = rows[:page_limit]
    items = [
        {
            "id": row.id,
            "reference_no": row.reference_no,
            "disco": row.disco,
            "consumer_name": row.consumer_name,
            "units": row.units,
            "grand_total": row.grand_total,
            "searched_at": row.searched_at.isoformat() if row.searched_at else None,
        }
        for row in page_rows
    ]
    next_cursor = page_rows[-1].id if has_more and page_rows else None
    return {"items": items, "next_cursor": next_cursor}


# ============================================================
# MOCK DATA (Fallback when the upstream server is down)
# ============================================================

MOCK_BILLS = {
    "19131331109052": {
        "reference_no": "19131331109052",
        "consumer_id": "1131721295",
        "name": "Mehnaz Fatima",
        "address": "W/O Shahid Mehmood, St No 5 Zia Town Ck No 204 Rb Fsd",
        "bill_month": "AUG 26",
        "reading_date": "2026-08-27",
        "current_units": 243,
        "current_bill": 11221,
        "grand_total": 24435,
        "due_date": "09 SEP 26",
        "disco": "FESCO",
        "history": [
            {"month": "Aug25", "units": 288, "bill": 11590, "payment": 0},
            {"month": "Sep25", "units": 225, "bill": 21303, "payment": 21303},
            {"month": "Oct25", "units": 177, "bill": 6431,  "payment": 6966},
            {"month": "Nov25", "units": 124, "bill": 4592,  "payment": 4987},
            {"month": "Dec25", "units": 92,  "bill": 2668,  "payment": 2907},
            {"month": "Jan26", "units": 96,  "bill": 2846,  "payment": 3096},
            {"month": "Feb26", "units": 80,  "bill": 2989,  "payment": 3237},
            {"month": "Mar26", "units": 94,  "bill": 4085,  "payment": 4412},
            {"month": "Apr26", "units": 61,  "bill": 1672,  "payment": 1801},
            {"month": "May26", "units": 224, "bill": 11066, "payment": 0},
            {"month": "Jun26", "units": 230, "bill": 22871, "payment": 23775},
            {"month": "Jul26", "units": 260, "bill": 12009, "payment": 0},
        ],
    }
}


# ============================================================
# HELPER: DATE CONVERTER
# ============================================================

def _convert_date(date_str: str | None) -> str | None:
    """Convert '27 AUG 26' to '2026-08-27' (ISO format)."""
    if not date_str:
        return None

    months = {
        "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04",
        "MAY": "05", "JUN": "06", "JUL": "07", "AUG": "08",
        "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12",
    }

    parts = date_str.strip().split()
    if len(parts) != 3:
        return None

    day, month_name, year_short = parts
    month = months.get(month_name.upper())
    if not month:
        return None

    year = f"20{year_short}" if len(year_short) == 2 else year_short
    return f"{year}-{month}-{int(day):02d}"


# ============================================================
# MAIN FUNCTION: LIVE FETCH WITH FALLBACK
# ============================================================

def get_bill_by_reference(ref_no: str, disco: str = "fesco") -> dict | None:
    """Fetch live bill data for a supported DISCO with debug fallback."""
    disco = str(disco or "").strip().lower()
    if disco not in SUPPORTED_DISCOS:
        raise PitcClientError(f"Unsupported DISCO: {disco}")

    if settings.demo_mode:
        demo_bill = deepcopy(MOCK_BILLS[next(iter(MOCK_BILLS))])
        demo_bill.update({
            "reference_no": ref_no,
            "consumer_id": ref_no[-10:],
            "name": "Demo Consumer",
            "address": "Demo data for local presentation",
            "disco": disco.upper(),
            "is_demo": True,
        })
        return demo_bill

    masked_ref = mask_reference(ref_no)
    start = time.perf_counter()
    logger.info(
        "live_fetch_start",
        extra={"ref": masked_ref, "disco": disco, "status": "start"},
    )

    try:
        html = fetch_bill_html(ref_no, disco=disco)
    except PitcClientError as e:
        logger.warning(
            "live_fetch_error",
            extra={
                "ref": masked_ref,
                "disco": disco,
                "status": "error",
                "error": type(e).__name__,
                "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            },
        )
        if settings.debug:
            return MOCK_BILLS.get(ref_no)
        raise

    if html:
        try:
            data = parse_bill_html(html)
        except Exception as e:
            logger.warning(
                "live_parse_error",
                extra={
                    "ref": masked_ref,
                    "disco": disco,
                    "status": "parse_error",
                    "error": type(e).__name__,
                },
            )
            data = None
        if data:
            data["reading_date"] = _convert_date(data.get("reading_date"))
            data["disco"] = disco.upper()
            logger.info(
                "live_fetch_complete",
                extra={
                    "ref": masked_ref,
                    "disco": disco,
                    "status": "success",
                    "units": data.get("current_units"),
                    "latency_ms": round((time.perf_counter() - start) * 1000, 1),
                },
            )
            return data

        if settings.debug:
            return MOCK_BILLS.get(ref_no)
        raise PitcParseError("Could not parse the PITC bill page")

    if settings.debug:
        return MOCK_BILLS.get(ref_no)

    logger.warning(
        "live_fetch_empty",
        extra={
            "ref": masked_ref,
            "disco": disco,
            "status": "empty",
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
        },
    )
    return None
