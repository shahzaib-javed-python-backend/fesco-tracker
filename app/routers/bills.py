import asyncio
import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.data import _convert_date
from app.database import get_db
from app.dependencies import (
    get_bill_data,
    get_history_from_db,
    get_units_stats_from_db,
    limiter,
    store_bill_data,
    validate_inputs,
)
from app.models import BillResponse
from app.schemas import ParseBillHtmlRequest
from app.services.alert_engine import (
    calculate_slab_savings,
    compare_with_last_year,
    get_units_stats,
    predict_monthly_units,
    smart_alert,
)
from app.services.fesco_client import parse_bill_html
from app.services.pdf_generator import generate_bill_pdf

router = APIRouter()


@router.get("/export-history/{ref_no}")
@limiter.limit("10/minute")
async def export_history(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    history = get_history_from_db(db, ref_no, disco)
    if not history:
        raise HTTPException(status_code=404, detail="No history available for this reference")

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=["month", "units", "bill", "payment"])
    writer.writeheader()
    writer.writerows(history)
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{disco}-{ref_no}-history.csv"'},
    )


@router.get("/bill/{ref_no}", response_model=BillResponse)
@limiter.limit("10/minute")
async def get_bill(
    request: Request,
    ref_no: str,
    disco: str = "fesco",
    db: Session = Depends(get_db),
):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(
        get_bill_data, db, ref_no, disco, record_history=True
    )
    return bill


@router.post("/bill/parse-html")
@limiter.limit("10/minute")
async def parse_bill_html_endpoint(
    request: Request,
    payload: ParseBillHtmlRequest,
    db: Session = Depends(get_db),
):
    """Parse raw PITC bill HTML and cache it for analytics, ML, and PDF routes."""
    bill = await asyncio.to_thread(parse_bill_html, payload.html_content)
    if not bill:
        raise HTTPException(status_code=400, detail="Could not parse bill HTML")

    ref_no, disco = validate_inputs(str(bill.get("reference_no") or ""), payload.disco)
    bill["reference_no"] = ref_no
    bill["reading_date"] = _convert_date(bill.get("reading_date")) or bill.get("reading_date")
    bill["disco"] = disco.upper()

    await asyncio.to_thread(
        store_bill_data, db, ref_no, disco, bill, record_history=True
    )
    return bill


@router.get("/history/{ref_no}")
@limiter.limit("20/minute")
async def get_history(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    history = get_history_from_db(db, ref_no, disco)
    return history


@router.get("/stats/{ref_no}")
@limiter.limit("20/minute")
async def get_stats(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    return get_units_stats_from_db(db, ref_no, disco)


@router.get("/download-pdf/{ref_no}")
@limiter.limit("5/minute")
async def download_pdf(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)
    history = get_history_from_db(db, ref_no, disco)

    reading_date = date.fromisoformat(bill["reading_date"])
    prediction = predict_monthly_units(bill["current_units"], reading_date)
    alert = smart_alert(bill["current_units"], prediction["predicted_units"])

    stats = get_units_stats(history) if history else {}
    comparison = compare_with_last_year(
        history, bill["current_units"], bill["bill_month"]
    ) if history else None
    savings = calculate_slab_savings(
        bill["current_units"],
        current_bill=bill.get("current_bill"),
        history=history,
    )

    pdf_bytes = await asyncio.to_thread(
        generate_bill_pdf, bill, alert, prediction, stats, comparison, savings
    )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="fesco-bill-{ref_no}.pdf"'
        },
    )
