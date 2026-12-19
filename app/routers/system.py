from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.dependencies import (
    STATIC_DIR,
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
async def health_check():
    return {
        "status": "ok",
        "service": settings.app_name,
        "version": settings.app_version,
        "demo_mode": settings.demo_mode,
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
async def get_search_history(request: Request, db: Session = Depends(get_db), limit: int = 20):
    require_public_history()
    limit = min(max(1, limit), 100)
    searches = db.query(SearchHistory)\
        .order_by(SearchHistory.searched_at.desc())\
        .limit(limit)\
        .all()

    return [
        {
            "id": s.id,
            "reference_no": s.reference_no,
            "disco": s.disco,
            "consumer_name": s.consumer_name,
            "units": s.units,
            "grand_total": s.grand_total,
            "searched_at": s.searched_at.isoformat() if s.searched_at else None,
        }
        for s in searches
    ]


@router.get("/db/popular-searches")
@limiter.limit("30/minute")
async def get_popular_searches(request: Request, db: Session = Depends(get_db), limit: int = 5):
    require_public_history()

    limit = min(max(1, limit), 20)
    popular = db.query(
        SearchHistory.reference_no,
        func.count(SearchHistory.reference_no).label("count")
    ).group_by(SearchHistory.reference_no)\
     .order_by(func.count(SearchHistory.reference_no).desc())\
     .limit(limit)\
     .all()

    return [{"reference_no": p[0], "count": p[1]} for p in popular]


@router.get("/db/cache-stats")
@limiter.limit("30/minute")
async def get_cache_stats(request: Request, db: Session = Depends(get_db)):
    require_public_history()
    total_cached = db.query(CachedBill).count()
    total_searches = db.query(SearchHistory).count()

    return {
        "total_cached_bills": total_cached,
        "total_searches": total_searches,
    }
