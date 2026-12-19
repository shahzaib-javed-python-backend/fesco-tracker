# ⚡ FESCO Bill Tracker

> 🎥 **[Watch the Project Demo Video on Facebook](https://www.facebook.com/reel/1675544374196516)** to see the FastAPI backend, caching, and ML predictions in action!

A production-grade Python backend for tracking live electricity bills across 10 Pakistani DISCOs with ML-based prediction and advanced analytics.

## ✨ Features

- 🔌 **Live PITC Fetching** — FESCO, LESCO, GEPCO, MEPCO, IESCO, PESCO, HESCO, QESCO, SEPCO, and TESCO
- 🤖 **Automatic CAPTCHA Solver** — `ddddocr` reads PITC CAPTCHA images automatically, with retries and clear error handling
- 🚨 **Smart Alerts** — 5 levels (safe / warning / danger / critical / early_warning)
- 🔮 **Seasonal ML Prediction** — scikit-learn models blended with Pakistani seasonal usage patterns
- 📊 **Pandas Analytics** — trends, seasonal patterns, and Z-score outliers
- 💰 **Tariff Savings Hints** — slab savings calculated from externalized NEPRA tariff config (`app/tariffs.json`)
- 📄 **PDF Export** — professional bill generation
- 🧩 **Anti-Fragile HTML Fallback** — `POST /bill/parse-html` accepts raw PITC HTML when scraping/OCR is blocked
- 🌐 **Bilingual** — English + Urdu (RTL)
- 🌙 **Dark Mode** + Tab Navigation
- 📱 **PWA** — installable on mobile/desktop
- 🐳 **Docker Ready** — production `Dockerfile` with non-root user and slim Python image
- 🔒 **8-Layer Security** — robust protection across multiple architectural tiers

## 🏗️ Architecture

- **Modular APIRouters** — routes are split into `app/routers/bills.py`, `app/routers/insights.py`, and `app/routers/system.py`; shared helpers and rate-limit setup live in `app/dependencies.py`.
- **Non-blocking concurrency** — synchronous PITC fetching, HTML parsing, analytics, ML inference, and PDF generation run through `asyncio.to_thread`, keeping the FastAPI event loop responsive.
- **SQLite concurrency** — WAL mode, `synchronous=NORMAL`, busy timeout, composite indexes, and throttled cleanup keep database access safe under load.
- **Schema version tracking** — `init_db()` records `schema_version` in `schema_meta`, and `/health` exposes the current schema version.
- **External tariff config** — slab thresholds, rates, and protected-consumer limits are loaded from `app/tariffs.json` with safe fallback defaults.
- **Cursor pagination** — `/db/search-history` returns `{items, next_cursor}` and accepts `before_id` for stable pagination.
- **Observability** — request ID and processing-time headers (`X-Request-ID`, `X-Process-Time`), structured logs, and cache hit/miss metrics in `/health`.

## 🔒 8-Layer Security

1. **Rate Limiting:** Protects endpoints against brute-force and DDoS attacks using `slowapi`.
2. **CORS Configuration:** Strictly restricts unauthorized cross-origin resource sharing.
3. **Security Headers:** Implements comprehensive HTTP headers (X-Frame-Options, X-Content-Type-Options, HSTS).
4. **Input Validation:** Strict data sanitization and payload validation using Pydantic models.
5. **SQL Injection Prevention:** Utilizes SQLAlchemy ORM parameterized queries.
6. **Error Handling & Masking:** Prevents stack trace leakage on production responses.
7. **Environment Isolation:** Sensitive configurations managed securely via `.env` variables.
8. **Request Logging & Auditing:** Tracks incoming requests with request IDs and masked reference numbers.

## 🛠️ Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend | FastAPI, SQLAlchemy, Pydantic |
| Data Science | Pandas, NumPy, scikit-learn |
| Scraping | requests, BeautifulSoup, lxml, ddddocr |
| PDF | ReportLab |
| Database | SQLite |
| Frontend | Vanilla JS, Chart.js |
| Security | slowapi, CORS, custom middleware |
| Deployment | Docker, Uvicorn |

## 📊 API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/bill/{ref_no}` | Live bill fetch |
| POST | `/bill/parse-html` | Parse raw PITC bill HTML (`html_content` + `disco`) and cache it for analytics, ML, and PDF routes |
| GET | `/alert/{ref_no}` | Smart alert |
| GET | `/predict/{ref_no}` | Month-end prediction |
| GET | `/analytics/{ref_no}` | Pandas analytics |
| GET | `/ml-predict/{ref_no}` | Seasonal ML prediction |
| GET | `/compare/{ref_no}` | Year-over-year comparison |
| GET | `/savings/{ref_no}` | Slab savings from `app/tariffs.json` |
| GET | `/download-pdf/{ref_no}` | PDF export |
| GET | `/db/search-history` | Cursor-paginated search history (`limit`, `before_id`) |
| GET | `/export-history/{ref_no}` | Download history as CSV |
| GET | `/privacy` | Privacy notice |
| GET | `/terms` | Terms of use |
| GET | `/contact` | Contact information |
| GET | `/health` | Service health, schema version, runtime mode, and cache metrics |
| GET | `/robots.txt` | Search crawler rules |
| GET | `/sitemap.xml` | Public SEO sitemap |

## 🚀 Quick Start

```bash
# Clone repository
git clone https://github.com/shahzaib-javed-python-backend/fesco-tracker.git
cd fesco-tracker

# Create virtual environment
python -m venv venv

# Activate (Windows)
venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Run server
uvicorn app.main:app --reload
```

## 🐳 Docker

```bash
docker build -t fesco-tracker .
docker run --rm -p 8000:8000 fesco-tracker
```

The container runs as a non-root user and honors the `PORT` environment variable.

## ⚙️ Configuration

- **Tariffs:** edit `app/tariffs.json` to update slab thresholds, rates, and protected-consumer limits without code changes.
- **CAPTCHA OCR:** `ddddocr` is installed from `requirements.txt` and loaded lazily on first use.
- **Database:** SQLite by default; `init_db()` creates tables, applies lightweight schema upgrades, and records the schema version.

## 🧪 Tests

```bash
python -m pytest -q
```

The GitHub Actions workflow runs tests on every push and pull request, plus a weekly schedule (`0 6 * * 1`) with Python 3.11.
