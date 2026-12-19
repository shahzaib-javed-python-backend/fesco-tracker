import asyncio
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import (
    get_bill_data,
    get_history_from_db,
    limiter,
    validate_inputs,
)
from app.models import AlertResponse
from app.schemas import MultiMeterAdviceRequest
from app.services.alert_engine import (
    advise_multi_meter,
    calculate_slab_savings,
    compare_with_last_year,
    predict_monthly_units,
    smart_alert,
)
from app.services.analytics import analyze_bill_history
from app.services.ml_predictor import predict_with_ml

router = APIRouter()


@router.get("/alert/{ref_no}", response_model=AlertResponse)
@limiter.limit("15/minute")
async def get_alert(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)

    reading_date = date.fromisoformat(bill["reading_date"])
    prediction = predict_monthly_units(bill["current_units"], reading_date)
    alert = smart_alert(bill["current_units"], prediction["predicted_units"])

    return {
        "reference_no": bill["reference_no"],
        "current_units": bill["current_units"],
        "status": alert["status"],
        "message": alert["message"],
        "color": alert["color"],
    }


@router.get("/predict/{ref_no}")
@limiter.limit("15/minute")
async def get_prediction(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)

    reading_date = date.fromisoformat(bill["reading_date"])
    prediction = predict_monthly_units(bill["current_units"], reading_date)

    return {
        "reference_no": bill["reference_no"],
        "current_units": bill["current_units"],
        **prediction,
    }


@router.get("/compare/{ref_no}")
@limiter.limit("15/minute")
async def get_comparison(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)
    history = get_history_from_db(db, ref_no, disco)

    comparison = compare_with_last_year(
        history,
        bill["current_units"],
        bill["bill_month"],
    )
    if not comparison:
        raise HTTPException(status_code=400, detail="Not enough data for comparison")

    return comparison


@router.get("/savings/{ref_no}")
@limiter.limit("15/minute")
async def get_savings(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)
    history = bill.get("history") or get_history_from_db(db, ref_no, disco)

    savings = calculate_slab_savings(
        bill["current_units"],
        current_bill=bill.get("current_bill"),
        history=history,
    )
    if not savings:
        raise HTTPException(status_code=400, detail="Could not calculate savings")

    return {
        "reference_no": bill["reference_no"],
        "current_units": bill["current_units"],
        **savings,
    }


@router.post("/multi-meter/advice")
@limiter.limit("20/minute")
async def multi_meter_advice(request: Request, payload: MultiMeterAdviceRequest):
    advice = await asyncio.to_thread(
        advise_multi_meter,
        [meter.model_dump() for meter in payload.meters],
    )
    return advice


@router.get("/analytics/{ref_no}")
@limiter.limit("20/minute")
async def get_analytics(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)
    history = bill.get("history") or get_history_from_db(db, ref_no, disco)

    analysis = await asyncio.to_thread(analyze_bill_history, history)
    if "error" in analysis:
        raise HTTPException(status_code=400, detail=analysis["error"])

    return {
        "reference_no": ref_no,
        "disco": disco,
        **analysis,
    }


@router.get("/ml-predict/{ref_no}")
@limiter.limit("5/minute")
async def get_ml_prediction(request: Request, ref_no: str, disco: str = "fesco", db: Session = Depends(get_db)):
    ref_no, disco = validate_inputs(ref_no, disco)
    bill = await asyncio.to_thread(get_bill_data, db, ref_no, disco)
    history = bill.get("history") or get_history_from_db(db, ref_no, disco)

    result = await asyncio.to_thread(
        predict_with_ml, history, ref_no, bill_month=bill.get("bill_month")
    )
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])

    return {
        "reference_no": ref_no,
        "disco": disco,
        **result,
    }
