from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.data import get_search_history_page
from app.database import get_db, get_schema_version
from app.dependencies import (
    STATIC_DIR,
    get_cache_metrics,
    limiter,
    require_public_history,
)
from app.models.search import CachedBill, SearchHistory

router = APIRouter()


@router.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json")


@router.get("/privacy")
async def privacy_page():
    return FileResponse(STATIC_DIR / "privacy.html")


@router.get("/terms")
async def terms_page():
    return FileResponse(STATIC_DIR / "terms.html")


@router.get("/contact")
async def contact_page():
    return FileResponse(STATIC_DIR / "contact.html")


@router.get("/")
def root():
    return FileResponse(STATIC_DIR / "index.html")


@router.get("/health")
async def health_check(db: Session = Depends(get_db)):
    metrics = get_cache_metrics()
    return {
        "status": "ok",
        "service": settings.app_name,
        "version": settings.app_version,
        "schema_version": get_schema_version(db),
        "demo_mode": settings.demo_mode,
        "cache": metrics,
        "cache_hits": metrics["hits"],
        "cache_misses": metrics["misses"],
    }


@router.get("/robots.txt", response_class=Response)
async def robots():
    return Response(
        content=(
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /db/\n"
            f"Sitemap: {settings.public_base_url.rstrip('/')}/sitemap.xml\n"
        ),
        media_type="text/plain",
    )


@router.get("/sitemap.xml", response_class=Response)
async def sitemap():
    base_url = settings.public_base_url.rstrip("/")
    return Response(
        content=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"<url><loc>{base_url}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>"
            f"<url><loc>{base_url}/#bill-search</loc><changefreq>weekly</changefreq><priority>0.9</priority></url>"
            f"<url><loc>{base_url}/#services</loc><changefreq>monthly</changefreq><priority>0.6</priority></url>"
            "</urlset>"
        ),
        media_type="application/xml",
    )


@router.get("/db/search-history")
@limiter.limit("30/minute")
async def get_search_history(
    request: Request,
    db: Session = Depends(get_db),
    limit: int = 20,
    before_id: Optional[int] = None,
):
    require_public_history()
    return get_search_history_page(db, limit=limit, before_id=before_id)


@router.get("/db/popular-searches")
@limiter.limit("30/minute")
async def get_popular_searches(request: Request, db: Session = Depends(get_db), limit: int = 5):
    require_public_history()

    limit = min(max(1, limit), 20)
    popular = db.query(
        SearchHistory.reference_no,
        func.count(SearchHistory.id).label("count"),
    ).group_by(SearchHistory.reference_no)\
     .order_by(func.count(SearchHistory.id).desc())\
     .limit(limit)\
     .all()

    return [{"reference_no": reference_no, "count": count} for reference_no, count in popular]


@router.get("/db/cache-stats")
@limiter.limit("30/minute")
async def get_cache_stats(request: Request, db: Session = Depends(get_db)):
    require_public_history()
    cached_count = db.query(func.count(CachedBill.id)).scalar_subquery()
    search_count = db.query(func.count(SearchHistory.id)).scalar_subquery()
    total_cached, total_searches = db.query(cached_count, search_count).one()

    return {
        "total_cached_bills": total_cached,
        "total_searches": total_searches,
    }
