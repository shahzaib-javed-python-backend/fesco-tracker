import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app.config import mask_reference, settings
from app.models.search import CachedBill, SearchHistory
from app.services.fesco_client import (
    InvalidReferenceError,
    PitcCaptchaError,
    PitcParseError,
    PitcUnreachableError,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

VALID_DISCOS = {"fesco", "lesco", "gepco", "mepco", "iesco",
                "pesco", "hesco", "qesco", "sepco", "tesco"}

limiter = Limiter(key_func=get_remote_address)


def require_public_history() -> None:
    if not settings.public_history_enabled:
        raise HTTPException(status_code=403, detail="Public search history is disabled")


def validate_inputs(ref_no: str, disco: str = "fesco") -> tuple:
    """Validate reference number and disco."""
    if not ref_no or not re.match(r"^[0-9]{14}$", ref_no, flags=re.ASCII):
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
    searches = db.query(SearchHistory)\
        .filter(SearchHistory.reference_no == ref_no, SearchHistory.disco == disco)\
        .order_by(SearchHistory.searched_at.asc())\
        .all()

    if not searches:
        return []

    history_dict = {}
    for s in searches:
        if not s.searched_at:
            continue
        month_key = s.searched_at.strftime("%b%y")
        history_dict[month_key] = {
            "month": month_key,
            "units": s.units or 0,
            "bill": s.grand_total or 0,
            "payment": s.grand_total or 0
        }

    return list(history_dict.values())


def _fetch_bill(ref_no: str, disco: str) -> dict:
    # Resolve through app.main so existing monkeypatch points stay valid.
    from app import main as main_module
    return main_module.get_bill_by_reference(ref_no, disco=disco)


def get_bill_data(db: Session, ref_no: str, disco: str) -> dict:
    cached = db.query(CachedBill).filter(
        CachedBill.reference_no == ref_no,
        CachedBill.disco == disco,
    ).first()

    if cached:
        age = datetime.now(timezone.utc).replace(tzinfo=None) - cached.fetched_at.replace(tzinfo=None)
        cached_bill = json.loads(cached.bill_data)
        if age < timedelta(minutes=settings.cache_ttl_minutes) and (
            settings.demo_mode or not cached_bill.get("is_demo", False)
        ):
            print(f"[CACHE] ✅ Fast Hit for {mask_reference(ref_no)}")
            return cached_bill

    print(f"[CACHE] ❌ Miss for {mask_reference(ref_no)} — Fetching from FESCO...")
    try:
        bill = _fetch_bill(ref_no, disco)
    except PitcUnreachableError:
        raise HTTPException(status_code=503, detail="Unable to connect to the PITC server")
    except PitcCaptchaError:
        raise HTTPException(status_code=503, detail="PITC requires a CAPTCHA — live bill cannot be fetched right now")
    except PitcParseError:
        raise HTTPException(status_code=502, detail="Could not parse the PITC bill page")
    except InvalidReferenceError:
        raise HTTPException(status_code=404, detail="Reference number not found")
    if not bill:
        raise HTTPException(status_code=404, detail="Reference number not found")

    if cached:
        cached.bill_data = json.dumps(bill, default=str)
        cached.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
    else:
        new_cache = CachedBill(
            reference_no=ref_no,
            disco=disco,
            bill_data=json.dumps(bill, default=str),
        )
        db.add(new_cache)

    db.commit()
    return bill
