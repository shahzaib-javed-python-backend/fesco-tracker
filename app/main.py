from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
import logging
import os
import re
import time
import uuid
from dotenv import load_dotenv

from app.database import init_db, SessionLocal  # noqa: F401
from app.config import mask_reference, settings, validate_production_settings
from app.data import get_bill_by_reference  # noqa: F401
from app.dependencies import (
    STATIC_DIR,
    limiter,
    validate_inputs,  # noqa: F401
)
from app.routers import bills, insights, system
from app.routers.system import root  # noqa: F401


# ============================================================
# CONFIGURATION
# ============================================================
load_dotenv()

DEBUG = os.getenv("DEBUG", "False").lower() == "true"

ALLOWED_ORIGINS = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000"
).split(",")
ALLOWED_ORIGINS = [origin.strip() for origin in ALLOWED_ORIGINS if origin.strip()]

validate_production_settings(DEBUG, ALLOWED_ORIGINS, settings.secret_key)


# ============================================================
# APP INIT
# ============================================================
app = FastAPI(
    title="FESCO Bill Tracker",
    description="Check your FESCO bill and get unit alerts",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

init_db()


# ============================================================
# SECURITY MIDDLEWARE
# ============================================================

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses."""
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        is_https = request.url.scheme == "https" or forwarded_proto == "https"
        if is_https and not DEBUG:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response


class RequestMetricsMiddleware(BaseHTTPMiddleware):
    """Attach request IDs and processing time headers, and log request metrics."""
    async def dispatch(self, request: Request, call_next):
        incoming_id = (request.headers.get("x-request-id") or "").strip()
        request_id = incoming_id or str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time"] = f"{duration_ms:.2f}"
        safe_path = _mask_references_in_text(request.url.path)
        logger.info(
            "request_complete",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": safe_path,
                "status": response.status_code,
                "process_time_ms": duration_ms,
            },
        )
        return response


app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestMetricsMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)


# ============================================================
# GLOBAL ERROR HANDLER
# ============================================================

logger = logging.getLogger(__name__)
_REFERENCE_RE = re.compile(r"\d{14}")


def _mask_references_in_text(value: str) -> str:
    return _REFERENCE_RE.sub(lambda m: mask_reference(m.group(0)), str(value or ""))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Log unexpected errors safely and return a structured JSON response."""
    safe_path = _mask_references_in_text(request.url.path)
    safe_error = _mask_references_in_text(str(exc))
    logger.error(
        "Unhandled error on %s %s (%s): %s",
        request.method,
        safe_path,
        type(exc).__name__,
        safe_error,
        extra={
            "method": request.method,
            "path": safe_path,
            "status": 500,
            "error": type(exc).__name__,
        },
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


# ============================================================
# STATIC & ROUTERS
# ============================================================

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.include_router(bills.router)
app.include_router(insights.router)
app.include_router(system.router)
