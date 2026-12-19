import json
import logging
import os
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone

# Force deterministic test settings before the app modules load.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["DEBUG"] = "False"
os.environ["DEMO_MODE"] = "False"
os.environ["PUBLIC_HISTORY_ENABLED"] = "False"
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["PUBLIC_BASE_URL"] = "https://example.test"
os.environ["ALLOWED_ORIGINS"] = "http://localhost:8000,http://127.0.0.1:8000"

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import app.database as database
import app.main as main_module
from app.config import (
    DEFAULT_SECRET_KEY,
    settings,
    validate_production_settings,
)
from app.data import MOCK_BILLS
from app.main import STATIC_DIR, app, root, validate_inputs
from app.models.search import CachedBill, SearchHistory
from app.schemas import BillRequest, EmailAlertRequest
from app.services.alert_engine import (
    advise_multi_meter,
    calculate_slab_savings,
    get_units_stats,
)
from app.services.analytics import analyze_bill_history


@pytest.fixture(autouse=True)
def isolated_test_environment(tmp_path, monkeypatch):
    """Use a temporary SQLite database and safe settings for every test."""
    db_path = tmp_path / "test_fesco.db"
    test_db_url = f"sqlite:///{db_path.as_posix()}"

    test_engine = create_engine(
        test_db_url,
        connect_args={"check_same_thread": False},
    )
    TestSessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
    )
    database.Base.metadata.create_all(bind=test_engine)

    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(main_module, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(main_module, "DEBUG", False)
    monkeypatch.setattr(database, "_last_cleanup_monotonic", None)

    monkeypatch.setattr(settings, "database_url", test_db_url)
    monkeypatch.setattr(settings, "debug", False)
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "public_history_enabled", False)
    monkeypatch.setattr(settings, "secret_key", "test-secret-key")
    monkeypatch.setattr(settings, "public_base_url", "https://example.test")

    yield
    test_engine.dispose()


def _demo_bill(**overrides):
    bill = deepcopy(MOCK_BILLS["19131331109052"])
    bill.update(overrides)
    return bill


def _use_fake_bill(monkeypatch, bill):
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(
        main_module,
        "get_bill_by_reference",
        lambda ref_no, disco="fesco": deepcopy(bill),
    )


def test_validate_inputs_accepts_supported_disco():
    assert validate_inputs("12345678901234", "HESCO") == (
        "12345678901234",
        "hesco",
    )


def test_validate_inputs_rejects_non_14_digit_reference():
    with pytest.raises(HTTPException) as error:
        validate_inputs("1234567890", "fesco")

    assert error.value.status_code == 400


def test_validate_inputs_rejects_non_ascii_digits():
    non_ascii_ref = "\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0660\u0661\u0662\u0663\u0664"
    assert len(non_ascii_ref) == 14

    with pytest.raises(HTTPException) as error:
        validate_inputs(non_ascii_ref, "fesco")

    assert error.value.status_code == 400

    with pytest.raises(ValidationError):
        BillRequest(reference_no=non_ascii_ref, disco="fesco")

    with pytest.raises(ValidationError):
        EmailAlertRequest(email="user@example.com", ref_no=non_ascii_ref)


def test_bill_request_matches_api_contract():
    request = BillRequest(reference_no="12345678901234", disco="hesco")

    assert request.disco == "hesco"


def test_root_uses_project_static_directory():
    assert root().path == STATIC_DIR / "index.html"


def test_empty_history_stats_are_safe():
    assert get_units_stats([]) == {
        "average_units": 0.0,
        "max_units": 0,
        "min_units": 0,
        "total_months": 0,
        "total_units": 0,
    }


def test_public_health_and_seo_endpoints():
    client = TestClient(app)

    health = client.get("/health")
    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")

    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert robots.status_code == 200
    assert "Sitemap:" in robots.text
    assert sitemap.status_code == 200
    assert "urlset" in sitemap.text

    for path in ("/privacy", "/terms", "/contact"):
        page = client.get(path)
        assert page.status_code == 200
        assert "Back to FESCO Bill Tracker" in page.text


def test_history_can_be_exported_as_csv(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)
    reference_no = "12345678901237"
    assert client.get(f"/bill/{reference_no}?disco=fesco").status_code == 200

    export = client.get(f"/export-history/{reference_no}?disco=fesco")

    assert export.status_code == 200
    assert "text/csv" in export.headers["content-type"]
    assert export.text.startswith("month,units,bill,payment")


def test_security_headers_and_private_history_default():
    client = TestClient(app)
    response = client.get("/health")

    assert response.headers["content-security-policy"].startswith("default-src")
    assert "strict-transport-security" not in response.headers
    assert client.get("/db/search-history").status_code == 403
    assert client.get("/db/popular-searches").status_code == 403
    assert client.get("/db/cache-stats").status_code == 403


def test_hsts_header_respects_forwarded_proto():
    client = TestClient(app)
    response = client.get("/health", headers={"x-forwarded-proto": "https"})

    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == (
        "max-age=31536000; includeSubDomains"
    )


def test_production_config_rejects_wildcard_origins():
    with pytest.raises(RuntimeError):
        validate_production_settings(False, ["*"], "strong-secret-key")

    with pytest.raises(RuntimeError):
        validate_production_settings(
            False,
            ["https://*.example.com"],
            "strong-secret-key",
        )


def test_production_config_warns_for_default_secret_key():
    with pytest.warns(RuntimeWarning):
        validate_production_settings(
            False,
            ["https://example.com"],
            DEFAULT_SECRET_KEY,
        )


def test_demo_bill_supports_analytics_and_ml(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)
    reference_no = "12345678901236"

    analytics = client.get(f"/analytics/{reference_no}?disco=fesco")
    ml_prediction = client.get(f"/ml-predict/{reference_no}?disco=fesco")

    assert analytics.status_code == 200
    assert analytics.json()["summary"]["total_months"] >= 3
    assert ml_prediction.status_code == 200
    data = ml_prediction.json()
    assert data["training_rows"] >= 6
    assert data["best_model"] in {"linear", "ridge"}
    assert "best_in_sample_r2" in data
    assert "model_saved" not in data


def test_ml_prediction_requires_six_history_records(monkeypatch):
    bill = _demo_bill(history=_demo_bill()["history"][:5])
    _use_fake_bill(monkeypatch, bill)
    client = TestClient(app)

    response = client.get("/ml-predict/12345678901234?disco=fesco")

    assert response.status_code == 400
    assert "6" in response.json()["detail"]


def test_analytics_success_and_short_history(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)

    success = client.get("/analytics/12345678901231?disco=fesco")
    assert success.status_code == 200
    assert success.json()["summary"]["total_months"] >= 3

    bill = _demo_bill(history=_demo_bill()["history"][:2])
    _use_fake_bill(monkeypatch, bill)
    short = client.get("/analytics/12345678901232?disco=fesco")
    assert short.status_code == 400
    assert "min 3" in short.json()["detail"]


def test_analytics_rejects_malformed_history(monkeypatch):
    history = deepcopy(_demo_bill()["history"][:3])
    history[1]["units"] = "not-a-number"
    bill = _demo_bill(history=history)
    _use_fake_bill(monkeypatch, bill)
    client = TestClient(app)

    response = client.get("/analytics/12345678901233?disco=fesco")

    assert response.status_code == 400
    assert "invalid units number" in response.json()["detail"]


def test_download_pdf_returns_valid_pdf(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)
    reference_no = "12345678901234"

    response = client.get(f"/download-pdf/{reference_no}?disco=fesco")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/pdf")
    assert f"fesco-bill-{reference_no}.pdf" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF")


def test_alert_prediction_and_comparison_endpoints(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)
    reference_no = "12345678901234"

    db = database.SessionLocal()
    db.add(
        SearchHistory(
            reference_no=reference_no,
            disco="fesco",
            units=300,
            grand_total=10000,
            searched_at=datetime(2025, 8, 15),
        )
    )
    db.commit()
    db.close()

    alert = client.get(f"/alert/{reference_no}?disco=fesco")
    prediction = client.get(f"/predict/{reference_no}?disco=fesco")
    comparison = client.get(f"/compare/{reference_no}?disco=fesco")

    assert alert.status_code == 200
    alert_data = alert.json()
    assert alert_data["reference_no"] == reference_no
    assert alert_data["status"] in {
        "safe",
        "warning",
        "danger",
        "critical",
        "early_warning",
    }
    assert {"message", "color", "current_units"} <= set(alert_data)

    assert prediction.status_code == 200
    prediction_data = prediction.json()
    assert {
        "reference_no",
        "current_units",
        "days_passed",
        "daily_average",
        "predicted_units",
    } <= set(prediction_data)

    assert comparison.status_code == 200
    comparison_data = comparison.json()
    assert {
        "current_month",
        "current_units",
        "last_year_month",
        "last_year_units",
        "change_percent",
        "direction",
        "message",
        "color",
    } <= set(comparison_data)


@pytest.mark.parametrize("units", [1, 50, 100, 150, 243, 500, 10000])
def test_savings_endpoint_handles_all_slab_ranges(monkeypatch, units):
    bill = _demo_bill(current_units=units)
    _use_fake_bill(monkeypatch, bill)
    client = TestClient(app)

    response = client.get("/savings/12345678901234?disco=fesco")

    assert response.status_code == 200
    data = response.json()
    assert data["reference_no"] == "19131331109052"
    assert data["current_units"] == units
    assert "type" in data
    assert "current_slab" in data
    assert "message" in data


def test_slab_savings_directly_handles_previous_gaps():
    assert calculate_slab_savings(50) is not None
    assert calculate_slab_savings(150) is not None
    assert calculate_slab_savings(10000) is not None


def test_stats_keys_match_for_empty_and_non_empty_history(monkeypatch):
    client = TestClient(app)
    reference_no = "12345678901238"

    empty = client.get(f"/stats/{reference_no}?disco=fesco")
    assert empty.status_code == 200
    empty_data = empty.json()
    assert empty_data["total_months"] == 0

    monkeypatch.setattr(settings, "demo_mode", True)
    assert client.get(f"/bill/{reference_no}?disco=fesco").status_code == 200
    non_empty = client.get(f"/stats/{reference_no}?disco=fesco")

    assert non_empty.status_code == 200
    non_empty_data = non_empty.json()
    assert set(empty_data) == set(non_empty_data)
    assert {
        "average_units",
        "max_units",
        "min_units",
        "total_months",
        "total_units",
    } == set(empty_data)
    assert non_empty_data["total_months"] >= 1


def test_parse_bill_html_ignores_urdu_labels_for_dates_and_bill_month():
    from app.services.fesco_client import parse_bill_html

    html = """
    <html><body>
      <div class="label-row">
        <span class="en-lbl">REFERENCE NO</span><span class="ur-lbl">حوالہ نمبر</span>
      </div>
      <div class="val-space val-space--ref-no">19 13133 1109061</div>
      <div class="right-panel-box">
        <div class="right-section-cell">
          <div class="right-panel-label-row">
            <span class="right-panel-en">BILL MONTH</span>
            <span class="ur-lbl">مہینہ بل</span>
          </div>
          <div class="right-main-val">NOV 26</div>
        </div>
        <div class="right-grid-2col">
          <div class="right-grid-cell">
            <span class="right-panel-en right-panel-en--block">READING DATE</span>
            <span class="ur-lbl right-panel-ur--block">تاریخ ریڈنگ</span>
            <span class="right-panel-date-val">27 NOV 26</span>
          </div>
          <div class="right-grid-cell">
            <span class="right-panel-en right-panel-en--block">ISSUE DATE</span>
            <span class="ur-lbl right-panel-ur--block">تاریخ اجراء</span>
            <span class="right-panel-date-val">29 NOV 26</span>
          </div>
        </div>
        <div class="right-section-cell right-section-cell--due">
          <div class="right-panel-label-row">
            <span class="right-panel-en right-panel-en--due">&#9888; DUE DATE</span>
            <span class="ur-lbl">مقررہ تاریخ</span>
          </div>
          <div class="right-main-val right-main-val--due">09 DEC 26</div>
        </div>
      </div>
      <div class="payable-card">
        <div class="payable-card-copy">
          <span class="payable-card-title">PAYABLE WITHIN</span>
          <span class="payable-card-title">DUE DATE</span>
          <span class="ur-lbl payable-card-urdu">مقررہ تاریخ تک واجب الادا</span>
        </div>
        <div class="payable-card-amount">3077</div>
      </div>
    </body></html>
    """

    bill = parse_bill_html(html)

    assert bill is not None
    assert bill["reference_no"] == "19131331109061"
    assert bill["bill_month"] == "NOV 26"
    assert bill["reading_date"] == "27 NOV 26"
    assert bill["issue_date"] == "29 NOV 26"
    assert bill["due_date"] == "09 DEC 26"


def test_ml_prediction_captures_pakistani_seasonal_pattern():
    from app.services.ml_predictor import predict_with_ml

    month_names = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ]
    seasonal_units = {
        1: 150, 2: 160, 3: 220, 4: 300, 5: 600, 6: 800,
        7: 850, 8: 800, 9: 650, 10: 400, 11: 200, 12: 150,
    }

    def make_history(start_year, start_month):
        history = []
        year, month = start_year, start_month
        for _ in range(12):
            history.append({
                "month": f"{month_names[month - 1]}{str(year)[2:]}",
                "units": seasonal_units[month],
            })
            month += 1
            if month > 12:
                month = 1
                year += 1
        return history

    # Aug 2024 .. Jul 2025 -> next month is Aug 2025 (peak summer).
    summer = predict_with_ml(make_history(2024, 8))
    # Feb 2024 .. Jan 2025 -> next month is Feb 2025 (winter low).
    winter = predict_with_ml(make_history(2024, 2))

    assert "error" not in summer and "error" not in winter
    assert summer["prediction"]["next_month_name"] == "Aug"
    assert summer["prediction"]["season_context"] == "Peak Summer"
    assert summer["prediction"]["same_month_last_year"] == 800
    assert winter["prediction"]["next_month_name"] == "Feb"
    assert winter["prediction"]["season_context"] == "Winter Low"
    assert winter["prediction"]["same_month_last_year"] == 160

    summer_units = summer["prediction"]["predicted_units"]
    winter_units = winter["prediction"]["predicted_units"]
    assert summer_units > 600
    assert winter_units < 300
    assert summer_units > winter_units

    # Next-month label must follow the current bill month (NOV 26 -> Dec).
    from_bill = predict_with_ml(make_history(2024, 8), bill_month="NOV 26")
    assert from_bill["prediction"]["next_month_name"] == "Dec"
    assert from_bill["prediction"]["next_month_num"] == 12

    # Existing keys stay present.
    assert {
        "models_compared",
        "best_model",
        "best_in_sample_r2",
        "training_rows",
        "prediction",
        "generated_at",
    } <= set(summer)
    assert {
        "predicted_units",
        "confidence_interval",
        "next_month_num",
        "next_month_name",
    } <= set(summer["prediction"])


@pytest.mark.parametrize(
    ("disco", "expected_url"),
    [
        ("fesco", "https://bill.pitc.com.pk/fescobill"),
        ("lesco", "https://bill.pitc.com.pk/lescobill"),
        ("gepco", "https://bill.pitc.com.pk/gepcobill"),
        ("mepco", "https://bill.pitc.com.pk/mepcobill"),
        ("iesco", "https://bill.pitc.com.pk/iescobill"),
        ("pesco", "https://bill.pitc.com.pk/pescobill"),
        ("hesco", "https://bill.pitc.com.pk/hescobill"),
        ("sepco", "https://bill.pitc.com.pk/sepcobill"),
        ("qesco", "https://bill.pitc.com.pk/qescobill"),
        ("tesco", "https://bill.pitc.com.pk/tescobill"),
    ],
)
def test_all_ten_disco_endpoints_are_mapped(disco, expected_url):
    from app.services.fesco_client import (
        DISCO_URLS,
        SUPPORTED_DISCOS,
        get_disco_url,
    )

    assert len(SUPPORTED_DISCOS) == 10
    assert DISCO_URLS[disco] == expected_url
    assert get_disco_url(disco) == expected_url
    assert get_disco_url(f"  {disco.upper()}  ") == expected_url


def test_unsupported_disco_is_rejected_safely():
    from app.services.fesco_client import (
        PitcClientError,
        fetch_bill_html,
        get_disco_url,
    )

    with pytest.raises(ValueError):
        get_disco_url("unknown")
    with pytest.raises(PitcClientError):
        fetch_bill_html("12345678901234", disco="unknown")


def test_parse_bill_html_never_raises_on_bad_input():
    from app.services.fesco_client import parse_bill_html

    assert parse_bill_html(None) is None
    assert parse_bill_html("") is None
    assert parse_bill_html("<html><body><div>broken") is None


def test_parse_bill_html_extracts_arrears_and_payment_status():
    from app.services.fesco_client import parse_bill_html

    unpaid_html = """
    <html><body>
      <div class="label-row"><span class="en-lbl">REFERENCE NO</span></div>
      <div class="val-space">19 13133 1109061</div>
      <table>
        <tr><td>PAYABLE WITHIN DUE DATE</td><td>24435</td></tr>
        <tr><td>CURRENT BILL</td><td>12515</td></tr>
      </table>
      <div class="history-row">
        <div class="history-cell">Aug25</div><div class="history-cell">Paid</div>
        <div class="history-cell">288</div><div class="history-cell">11590</div>
        <div class="history-cell">11590</div>
      </div>
      <div class="history-row">
        <div class="history-cell">Sep25</div><div class="history-cell">Unpaid</div>
        <div class="history-cell">225</div><div class="history-cell">21303</div>
        <div class="history-cell">0</div>
      </div>
    </body></html>
    """
    bill = parse_bill_html(unpaid_html)
    assert bill is not None
    assert bill["payment_status"] == "UNPAID"
    assert bill["arrears"] == 11920

    paid_html = """
    <html><body>
      <div class="label-row"><span class="en-lbl">REFERENCE NO</span></div>
      <div class="val-space">19 13133 1109061</div>
      <table>
        <tr><td>PAYABLE WITHIN DUE DATE</td><td>10000</td></tr>
        <tr><td>CURRENT BILL</td><td>12515</td></tr>
        <tr><td>BILL STATUS</td><td>PAID</td></tr>
      </table>
    </body></html>
    """
    paid = parse_bill_html(paid_html)
    assert paid is not None
    assert paid["payment_status"] == "PAID"
    assert paid["arrears"] == 0


def test_cleanup_expired_records_prunes_cache_and_history():
    db = database.SessionLocal()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add_all(
        [
            CachedBill(
                reference_no="11111111111111",
                disco="fesco",
                bill_data="{}",
                fetched_at=now - timedelta(minutes=60),
            ),
            CachedBill(
                reference_no="22222222222222",
                disco="fesco",
                bill_data="{}",
                fetched_at=now,
            ),
        ]
    )
    for day in range(1, 6):
        db.add(
            SearchHistory(
                reference_no=f"1234567890123{day}",
                disco="fesco",
                units=100 + day,
                searched_at=now - timedelta(days=6 - day),
            )
        )
    db.commit()
    db.close()

    result = database.cleanup_expired_records(
        cache_ttl_minutes=10,
        max_history_rows=2,
        force=True,
    )

    assert result == {"deleted_cached_bills": 1, "deleted_history_rows": 3}

    db = database.SessionLocal()
    try:
        remaining_cache = db.query(CachedBill).all()
        remaining_history = db.query(SearchHistory).order_by(SearchHistory.searched_at.asc()).all()
        assert [row.reference_no for row in remaining_cache] == ["22222222222222"]
        assert [row.reference_no for row in remaining_history] == [
            "12345678901234",
            "12345678901235",
        ]
    finally:
        db.close()


def test_global_exception_handler_masks_reference_and_hides_traceback(caplog):
    from fastapi import APIRouter

    temp_router = APIRouter()

    @temp_router.get("/__test_unhandled/{ref_no}")
    def _boom(ref_no: str):
        raise RuntimeError(f"boom {ref_no}")

    app.include_router(temp_router)
    ref_no = "12345678901234"
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with caplog.at_level(logging.ERROR):
            response = client.get(f"/__test_unhandled/{ref_no}")
    finally:
        app.router.routes = [
            route for route in app.router.routes
            if not getattr(route, "path", "").startswith("/__test_unhandled")
        ]

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert ref_no not in response.text
    assert "Traceback" not in response.text
    assert "1234****34" in caplog.text
    assert ref_no not in caplog.text


def test_search_history_cursor_pagination(monkeypatch):
    monkeypatch.setattr(settings, "public_history_enabled", True)
    db = database.SessionLocal()
    try:
        for index in range(3):
            db.add(
                SearchHistory(
                    reference_no=f"1234567890123{index}",
                    disco="fesco",
                    units=100 + index,
                    grand_total=1000 + index,
                    searched_at=datetime(2025, 8, 1 + index),
                )
            )
        db.commit()
    finally:
        db.close()

    client = TestClient(app)
    first = client.get("/db/search-history?limit=2")
    assert first.status_code == 200
    payload = first.json()
    assert len(payload["items"]) == 2
    assert payload["next_cursor"] == payload["items"][-1]["id"]
    assert {
        "id",
        "reference_no",
        "disco",
        "consumer_name",
        "units",
        "grand_total",
        "searched_at",
    } == set(payload["items"][0])

    second = client.get(
        f"/db/search-history?limit=2&before_id={payload['next_cursor']}"
    )
    assert second.status_code == 200
    second_payload = second.json()
    assert len(second_payload["items"]) == 1
    assert second_payload["next_cursor"] is None


def test_request_id_and_process_time_headers():
    client = TestClient(app)

    reused = client.get("/health", headers={"X-Request-ID": "req-abc-123"})
    assert reused.status_code == 200
    assert reused.headers["X-Request-ID"] == "req-abc-123"
    assert float(reused.headers["X-Process-Time"]) >= 0

    generated = client.get("/health")
    assert generated.status_code == 200
    uuid.UUID(generated.headers["X-Request-ID"])
    assert float(generated.headers["X-Process-Time"]) >= 0


def test_health_exposes_cache_metrics(monkeypatch):
    from app.dependencies import get_cache_metrics, reset_cache_metrics

    reset_cache_metrics()
    monkeypatch.setattr(settings, "demo_mode", True)
    client = TestClient(app)
    reference_no = "12345678901234"

    assert client.get(f"/bill/{reference_no}?disco=fesco").status_code == 200
    assert client.get(f"/bill/{reference_no}?disco=fesco").status_code == 200

    metrics = get_cache_metrics()
    assert metrics["hits"] >= 1
    assert metrics["misses"] >= 1

    health = client.get("/health").json()
    assert health["cache"]["hits"] == metrics["hits"]
    assert health["cache"]["misses"] == metrics["misses"]
    assert health["cache_hits"] == metrics["hits"]
    assert health["cache_misses"] == metrics["misses"]


def test_tariffs_json_loads_with_safe_fallback(tmp_path):
    from app.services.alert_engine import (
        DEFAULT_TARIFF_CONFIG,
        TARIFF_CONFIG,
        check_unit_alert,
        load_tariff_config,
    )

    assert TARIFF_CONFIG["effective_date"] == "2026-02-12"
    assert TARIFF_CONFIG["protected_consumer_limit_units"] == 200
    assert TARIFF_CONFIG["critical_usage_threshold_units"] == 300
    assert len(TARIFF_CONFIG["slabs"]) == 8
    assert TARIFF_CONFIG["slabs"][0]["rate"] == 22.44
    assert TARIFF_CONFIG["slabs"][-1]["rate"] == 47.20
    assert TARIFF_CONFIG["protected_slabs"][0]["rate"] == 10.54
    assert check_unit_alert(190)["status"] == "safe"
    assert check_unit_alert(200)["status"] == "warning"
    assert check_unit_alert(201)["status"] == "danger"
    assert check_unit_alert(301)["status"] == "critical"

    missing = tmp_path / "missing.json"
    assert load_tariff_config(missing) == DEFAULT_TARIFF_CONFIG

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    assert load_tariff_config(malformed) == DEFAULT_TARIFF_CONFIG

    custom = tmp_path / "custom.json"
    custom.write_text(
        json.dumps(
            {
                "version": "2027-01",
                "currency": "PKR",
                "protected_consumer_limit_units": 300,
                "warning_buffer_units": 10,
                "critical_usage_threshold_units": 400,
                "slab_proximity_units": 20,
                "slabs": [
                    {"name": "Flat", "min": 1, "max": 500, "rate": 50.0},
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_tariff_config(custom)
    assert loaded["protected_consumer_limit_units"] == 300
    assert loaded["critical_usage_threshold_units"] == 400
    assert loaded["slabs"][0]["rate"] == 50.0


_SAMPLE_PITC_BILL_HTML = """
<html><body>
  <div class="label-row">
    <span class="en-lbl">REFERENCE NO</span>
  </div>
  <div class="val-space val-space--ref-no">19 13133 1109061</div>
  <div class="label-row">
    <span class="en-lbl">UNITS</span>
  </div>
  <div class="val-space">243</div>
  <div class="right-panel-box">
    <div class="right-section-cell">
      <div class="right-panel-label-row">
        <span class="right-panel-en">BILL MONTH</span>
        <span class="ur-lbl">مہینہ بل</span>
      </div>
      <div class="right-main-val">NOV 26</div>
    </div>
    <div class="right-grid-2col">
      <div class="right-grid-cell">
        <span class="right-panel-en right-panel-en--block">READING DATE</span>
        <span class="ur-lbl right-panel-ur--block">تاریخ ریڈنگ</span>
        <span class="right-panel-date-val">27 NOV 26</span>
      </div>
    </div>
  </div>
  <div class="payable-card">
    <div class="payable-card-amount">3077</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Aug25</div><div class="history-cell">Paid</div>
    <div class="history-cell">288</div><div class="history-cell">11590</div>
    <div class="history-cell">0</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Sep25</div><div class="history-cell">Paid</div>
    <div class="history-cell">225</div><div class="history-cell">21303</div>
    <div class="history-cell">21303</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Oct25</div><div class="history-cell">Paid</div>
    <div class="history-cell">177</div><div class="history-cell">6431</div>
    <div class="history-cell">6966</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Nov25</div><div class="history-cell">Paid</div>
    <div class="history-cell">124</div><div class="history-cell">4592</div>
    <div class="history-cell">4987</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Dec25</div><div class="history-cell">Paid</div>
    <div class="history-cell">92</div><div class="history-cell">2668</div>
    <div class="history-cell">2907</div>
  </div>
  <div class="history-row">
    <div class="history-cell">Jan26</div><div class="history-cell">Paid</div>
    <div class="history-cell">96</div><div class="history-cell">2846</div>
    <div class="history-cell">3096</div>
  </div>
</body></html>
"""


def test_parse_html_endpoint_caches_bill_for_analytics_and_pdf():
    client = TestClient(app)

    parsed = client.post(
        "/bill/parse-html",
        json={"html_content": _SAMPLE_PITC_BILL_HTML, "disco": "fesco"},
    )
    assert parsed.status_code == 200
    data = parsed.json()
    assert data["reference_no"] == "19131331109061"
    assert data["disco"] == "FESCO"
    assert data["current_units"] == 243
    assert data["reading_date"] == "2026-11-27"
    assert len(data["history"]) == 6

    reference_no = data["reference_no"]
    prediction = client.get(f"/predict/{reference_no}?disco=fesco")
    analytics = client.get(f"/analytics/{reference_no}?disco=fesco")
    pdf = client.get(f"/download-pdf/{reference_no}?disco=fesco")

    assert prediction.status_code == 200
    assert prediction.json()["current_units"] == 243
    assert analytics.status_code == 200
    assert analytics.json()["summary"]["total_months"] == 6
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")


def test_schema_version_is_tracked_and_exposed_in_health():
    database.init_db()
    db = database.SessionLocal()
    try:
        stored = db.execute(
            text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
        ).scalar()
        assert stored == str(database.SCHEMA_VERSION)
        assert database.get_schema_version(db) == database.SCHEMA_VERSION
    finally:
        db.close()

    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["schema_version"] == database.SCHEMA_VERSION


def test_parse_html_endpoint_rejects_bad_html_and_disco():
    client = TestClient(app)

    bad_html = client.post(
        "/bill/parse-html",
        json={"html_content": "<html><body>broken</body></html>", "disco": "fesco"},
    )
    bad_disco = client.post(
        "/bill/parse-html",
        json={"html_content": _SAMPLE_PITC_BILL_HTML, "disco": "unknown"},
    )

    assert bad_html.status_code == 400
    assert bad_disco.status_code == 422


def _monthly_history(units_list):
    month_names = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ]
    history = []
    for index, units in enumerate(units_list):
        year = 25 + index // 12
        month = f"{month_names[index % 12]}{year}"
        history.append({
            "month": month,
            "units": units,
            "bill": units * 25,
            "payment": 0,
        })
    return history


def test_slab_savings_uses_live_bill_rate_and_protected_status():
    protected_history = _monthly_history([150] * 6)
    result = calculate_slab_savings(
        90,
        current_bill=1350,
        history=protected_history,
    )

    assert result["is_protected"] is True
    assert result["consumer_type"] == "protected"
    assert result["rate_source"] == "bill"
    assert result["effective_rate"] == 15.0
    assert result["current_slab"].startswith("Protected")
    assert result["type"] == "warning"
    assert result["savings_rs"] == 150

    fallback = calculate_slab_savings(90)
    assert fallback["rate_source"] == "tariffs"
    assert fallback["effective_rate"] == 22.44
    assert fallback["is_protected"] is False

    unprotected_history = _monthly_history([150, 150, 150, 150, 150, 250])
    unprotected = calculate_slab_savings(
        90,
        current_bill=1350,
        history=unprotected_history,
    )
    assert unprotected["is_protected"] is False

    older_high_history = _monthly_history([250] + [150] * 6)
    assert calculate_slab_savings(
        150,
        current_bill=3000,
        history=older_high_history,
    )["is_protected"] is True


def test_multi_meter_advice_endpoint_and_over_limit_plan():
    client = TestClient(app)
    response = client.post(
        "/multi-meter/advice",
        json={
            "meters": [
                {"name": "Meter 1", "units": 190},
                {"name": "Meter 2", "units": 30},
            ]
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["protected_limit"] == 200
    assert data["can_stay_protected"] is True
    assert data["switch_from"] == "Meter 1"
    assert data["switch_to"] == "Meter 2"
    assert data["switch_after_units"] == 10
    assert "Meter 2" in data["recommendation"]
    assert data["meters"][0]["status"] == "warning"
    assert data["meters"][0]["headroom"] == 10
    assert data["meters"][1]["headroom"] == 170

    over = advise_multi_meter([
        {"name": "Meter 1", "units": 220},
        {"name": "Meter 2", "units": 30},
    ])
    assert over["units_to_shift"] == 20
    assert over["transfers"][0] == {
        "from": "Meter 1",
        "to": "Meter 2",
        "units": 20,
    }

    too_few = client.post(
        "/multi-meter/advice",
        json={"meters": [{"name": "Meter 1", "units": 190}]},
    )
    assert too_few.status_code == 422


def test_analytics_trend_handles_recent_drop_and_zero_usage():
    dropping_history = _monthly_history(
        [100, 120, 140, 160, 180, 200, 220, 240, 260, 100, 60, 40]
    )
    dropping = analyze_bill_history(dropping_history)
    assert dropping["trend"]["direction"] == "decreasing"
    assert dropping["trend"]["recent_3m_avg"] < dropping["trend"]["avg_12m"]

    idle_history = _monthly_history(
        [100, 120, 140, 160, 180, 200, 220, 240, 260, 280, 300, 0]
    )
    idle = analyze_bill_history(idle_history)
    assert idle["trend"]["direction"] == "low_usage"
    assert "0 units" in idle["trend"]["message"]
