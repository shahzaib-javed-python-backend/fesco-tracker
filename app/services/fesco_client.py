import logging
import random
import re
import threading
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from app.config import mask_reference, settings

try:
    import ddddocr
except Exception:  # pragma: no cover - optional dependency
    ddddocr = None


logger = logging.getLogger(__name__)

CAPTCHA_MAX_ATTEMPTS = 3
FETCH_BUDGET_MULTIPLIER = 2.0
TRANSIENT_RETRY_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_MAX_SECONDS = 4.0
BACKOFF_JITTER_SECONDS = 0.35
CAPTCHA_IMAGE_HEADERS = {
    "Accept": "image/avif,image/webp,image/apng,image/png,image/*,*/*;q=0.8",
}

_ocr_reader = None
_ocr_lock = threading.Lock()

# All 10 supported Pakistani DISCOs and their PITC bill endpoints.
DISCO_URLS = {
    "fesco": "https://bill.pitc.com.pk/fescobill",
    "lesco": "https://bill.pitc.com.pk/lescobill",
    "gepco": "https://bill.pitc.com.pk/gepcobill",
    "mepco": "https://bill.pitc.com.pk/mepcobill",
    "iesco": "https://bill.pitc.com.pk/iescobill",
    "pesco": "https://bill.pitc.com.pk/pescobill",
    "hesco": "https://bill.pitc.com.pk/hescobill",
    "qesco": "https://bill.pitc.com.pk/qescobill",
    "sepco": "https://bill.pitc.com.pk/sepcobill",
    "tesco": "https://bill.pitc.com.pk/tescobill",
}

SUPPORTED_DISCOS = frozenset(DISCO_URLS)


def get_disco_url(disco: str | None) -> str:
    """Return the PITC endpoint for a supported DISCO code, or raise ValueError."""
    code = str(disco or "").strip().lower()
    try:
        return DISCO_URLS[code]
    except KeyError:
        raise ValueError(f"Unsupported DISCO: {disco}") from None

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/152.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}


# ============================================================
# DISTINCT ERRORS
# ============================================================

class PitcClientError(Exception):
    """Base error for live PITC bill operations."""


class PitcUnreachableError(PitcClientError):
    """PITC server is unreachable, timed out, or failed TLS/HTTP."""


class InvalidReferenceError(PitcClientError):
    """PITC is reachable but the reference number was not found."""


class PitcCaptchaError(PitcClientError):
    """PITC requires an image CAPTCHA before showing the bill."""


class PitcParseError(PitcClientError):
    """PITC returned a page, but the bill layout could not be parsed."""


# ============================================================
# FETCH HELPERS
# ============================================================

def _normalize_reference(ref_no: str | None) -> str:
    return re.sub(r"\D", "", str(ref_no or ""))


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with random jitter for transient network errors."""
    base = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1)))
    return base + random.uniform(0, BACKOFF_JITTER_SECONDS)


def _extract_hidden_fields(soup: BeautifulSoup) -> dict:
    """ASP.NET hidden fields nikalo (saare hidden inputs)."""
    fields = {}
    for tag in soup.find_all("input", {"type": "hidden"}):
        name = tag.get("name")
        if name:
            fields[name] = tag.get("value", "")
    return fields


def _extract_form_action(soup: BeautifulSoup, home_url: str) -> str:
    form = soup.find("form", id="SubmitForm") or soup.find("form")
    if form and form.get("action"):
        return urljoin(home_url, form["action"])
    return home_url


def _has_captcha_form(soup: BeautifulSoup) -> bool:
    return bool(
        soup.find("input", {"name": "captchaInput"})
        or soup.find(id="captchaImage")
        or soup.find("input", {"name": re.compile(r"captcha", re.I)})
    )


def _get_ocr_reader():
    """Lazy, thread-safe ddddocr reader; None if missing or failed to load."""
    global _ocr_reader
    if ddddocr is None:
        return None
    if _ocr_reader is None:
        with _ocr_lock:
            if _ocr_reader is None:
                try:
                    _ocr_reader = ddddocr.DdddOcr(show_ad=False)
                except Exception as e:  # pragma: no cover - runtime guard
                    logger.warning("ddddocr init failed: %s", e)
                    return None
    return _ocr_reader


def _get_captcha_image_url(soup: BeautifulSoup, home_url: str) -> str | None:
    img = soup.find("img", id="captchaImage") or soup.find(
        "img", src=re.compile(r"captcha", re.I)
    )
    src = (img.get("src") or "").strip() if img else ""
    if not src:
        return None
    return urljoin(home_url, src)


def _solve_captcha(
    session: requests.Session,
    home_url: str,
    soup: BeautifulSoup,
    timeout: int,
) -> str | None:
    """Download CAPTCHA image bytes for the current session and read them with ddddocr."""
    reader = _get_ocr_reader()
    if reader is None:
        return None

    captcha_url = _get_captcha_image_url(soup, home_url)
    if not captcha_url:
        return None

    try:
        response = session.get(
            captcha_url,
            headers={**CAPTCHA_IMAGE_HEADERS, "Referer": home_url},
            timeout=timeout,
            verify=True,
        )
        response.raise_for_status()
        if not response.content:
            return None
        with _ocr_lock:
            text = reader.classification(response.content)
    except Exception as e:
        logger.warning("CAPTCHA OCR failed: %s", e)
        return None

    text = re.sub(r"\s+", "", str(text or ""))
    return text or None


def _is_invalid_reference_response(html: str, soup: BeautifulSoup | None = None) -> bool:
    """Sirf visible/server validation errors check karo, hidden page boilerplate nahi."""
    if not html:
        return False
    soup = soup or BeautifulSoup(html, "lxml")

    ua = soup.find(id="ua")
    if ua:
        msg = _clean_text(ua.get_text(" ", strip=True))
        if msg and re.search(r"captcha", msg, re.I):
            return False
        if msg and re.search(r"invalid|not found|no record|error", msg, re.I):
            return True

    validator = soup.find(id="RegularExpressionValidator2")
    if validator:
        style = (validator.get("style") or "").replace(" ", "").lower()
        text = _clean_text(validator.get_text(" ", strip=True))
        if text and "display:none" not in style:
            return True

    visible_text = _clean_text(soup.get_text(" ", strip=True)).upper()
    for phrase in (
        "REFERENCE NUMBER NOT FOUND",
        "NO RECORD FOUND",
        "INVALID REFERENCE NUMBER",
        "REFERENCE NO NOT FOUND",
    ):
        if phrase in visible_text:
            return True
    return False


def _looks_like_bill_html(html: str) -> bool:
    if not html:
        return False
    lower = html.lower()
    if any(
        marker in lower
        for marker in (
            "consumer-detail-card",
            "history-row",
            "charges-bd-row",
            "payable-card-amount",
            "right-main-val",
        )
    ):
        return True
    soup = BeautifulSoup(html, "lxml")
    text_upper = _clean_text(soup.get_text(" ", strip=True)).upper()
    return "PAYABLE WITHIN DUE DATE" in text_upper or "BILL HISTORY" in text_upper


def fetch_bill_html(ref_no: str, disco: str = "fesco") -> str:
    """
    PITC se bill HTML laata hai.
    - Sahi URL, browser headers, Referer/Origin, SSL verify aur redirects.
    - Direct /general endpoint try karta hai.
    - Phir ASP.NET form POST karta hai aur U/R (Urban/Rural) dono try karta hai.
    - CAPTCHA / invalid reference / unreachable ke liye alag errors deta hai.
    """
    normalized_ref = _normalize_reference(ref_no)
    if not re.fullmatch(r"\d{14}", normalized_ref):
        logger.info("[%s] Invalid reference format: %s", disco.upper(), mask_reference(ref_no))
        raise InvalidReferenceError("Reference number must be exactly 14 digits")

    normalized_disco = str(disco or "").strip().lower()
    masked_ref = mask_reference(normalized_ref)
    try:
        home_url = get_disco_url(normalized_disco)
    except ValueError as e:
        logger.info(
            "pitc_unsupported_disco",
            extra={"disco": normalized_disco, "ref": masked_ref, "status": "rejected"},
        )
        raise PitcClientError(str(e)) from e
    general_url = f"{home_url.rstrip('/')}/general"

    start_time = time.monotonic()
    deadline = start_time + max(1.0, float(settings.fesco_timeout) * FETCH_BUDGET_MULTIPLIER)

    def remaining_budget() -> float:
        return deadline - time.monotonic()

    def request_timeout() -> float:
        remaining = remaining_budget()
        if remaining <= 0:
            raise PitcUnreachableError("PITC request budget exceeded")
        return min(float(settings.fesco_timeout), remaining)

    session = requests.Session()
    session.headers.update(HEADERS)
    session.verify = True
    session.max_redirects = 10

    def request_with_retry(method: str, url: str, **kwargs):
        """Retry transient network/timeout errors with exponential backoff + jitter."""
        for attempt in range(1, TRANSIENT_RETRY_ATTEMPTS + 1):
            try:
                return session.request(
                    method, url, timeout=request_timeout(), **kwargs
                )
            except (requests.Timeout, requests.ConnectionError) as e:
                if attempt >= TRANSIENT_RETRY_ATTEMPTS or remaining_budget() <= 0:
                    raise
                delay = min(_backoff_delay(attempt), max(0.0, remaining_budget()))
                logger.warning(
                    "pitc_retry_backoff",
                    extra={
                        "disco": normalized_disco,
                        "ref": masked_ref,
                        "status": "retrying",
                        "attempt": attempt,
                        "delay_ms": round(delay * 1000, 1),
                        "error": type(e).__name__,
                    },
                )
                time.sleep(delay)
        raise PitcUnreachableError("PITC request failed after retries")

    try:
        # 1) Direct GET endpoint (best effort; some DISCOs may return 404/redirect)
        direct = None
        try:
            direct = request_with_retry(
                "GET",
                general_url,
                params={"refno": normalized_ref},
                headers={"Referer": home_url},
                allow_redirects=True,
                verify=True,
            )
            direct.raise_for_status()
        except requests.RequestException as e:
            logger.debug("[%s] Direct PITC URL failed: %s", normalized_disco.upper(), e)
            direct = None

        if direct is not None:
            if _looks_like_bill_html(direct.text):
                logger.info(
                    "pitc_fetch_complete",
                    extra={
                        "disco": normalized_disco,
                        "ref": masked_ref,
                        "status": "direct_success",
                        "latency_ms": round((time.monotonic() - start_time) * 1000, 1),
                    },
                )
                return direct.text
            if _is_invalid_reference_response(direct.text):
                logger.info("[%s] Invalid reference reported by direct URL for %s", normalized_disco.upper(), mask_reference(normalized_ref))
                raise InvalidReferenceError("Reference number not found on PITC")

        # 2) Homepage se tokens lo, CAPTCHA solve karo, phir form POST karo.
        # ruCodeTextBox: "" (default U), "U" (Urban), "R" (Rural)
        invalid_seen = False
        captcha_seen = False
        captcha_rejected = False
        captcha_ocr_missing = False
        last_html = ""

        for ru_code in ("", "U", "R"):
            for attempt in range(1, CAPTCHA_MAX_ATTEMPTS + 1):
                if remaining_budget() <= 0:
                    raise PitcUnreachableError("PITC request budget exceeded")
                home_response = request_with_retry(
                    "GET",
                    home_url,
                    allow_redirects=True,
                    verify=True,
                )
                home_response.raise_for_status()

                home_soup = BeautifulSoup(home_response.text, "lxml")
                hidden_fields = _extract_hidden_fields(home_soup)
                submit_url = _extract_form_action(home_soup, home_url)
                has_captcha = _has_captcha_form(home_soup)

                form_data = {
                    **hidden_fields,
                    "rbSearchByList": "refno",
                    "searchTextBox": normalized_ref,
                    "ruCodeTextBox": ru_code,
                    "btnSearch": "Search",
                }

                if has_captcha:
                    captcha_seen = True
                    captcha_text = _solve_captcha(
                        session, home_url, home_soup, request_timeout()
                    )
                    if not captcha_text:
                        captcha_ocr_missing = True
                        logger.warning(
                            "[%s] CAPTCHA present but could not be solved (ddddocr missing or OCR failed) for %s",
                            normalized_disco.upper(),
                            mask_reference(normalized_ref),
                        )
                        break
                    form_data["captchaInput"] = captcha_text
                else:
                    form_data.pop("captchaInput", None)

                bill_response = request_with_retry(
                    "POST",
                    submit_url,
                    data=form_data,
                    headers={
                        "Referer": home_url,
                        "Origin": "https://bill.pitc.com.pk",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    allow_redirects=True,
                    verify=True,
                )
                bill_response.raise_for_status()
                html = bill_response.text
                last_html = html

                if _looks_like_bill_html(html):
                    logger.info(
                        "pitc_fetch_complete",
                        extra={
                            "disco": normalized_disco,
                            "ref": masked_ref,
                            "status": "form_success",
                            "ru_code": ru_code or "U",
                            "attempt": attempt,
                            "latency_ms": round((time.monotonic() - start_time) * 1000, 1),
                        },
                    )
                    return html

                if _is_invalid_reference_response(html):
                    invalid_seen = True
                    logger.info(
                        "[%s] Reference rejected by PITC for %s (ru=%s)",
                        normalized_disco.upper(),
                        mask_reference(normalized_ref),
                        ru_code or "U",
                    )
                    break

                response_soup = BeautifulSoup(html, "lxml")
                if has_captcha and _has_captcha_form(response_soup):
                    captcha_rejected = True
                    logger.info(
                        "[%s] CAPTCHA rejected for %s (ru=%s, attempt %d/%d)",
                        normalized_disco.upper(),
                        mask_reference(normalized_ref),
                        ru_code or "U",
                        attempt,
                        CAPTCHA_MAX_ATTEMPTS,
                    )
                    continue

                break

            if captcha_ocr_missing:
                break

        # 3) Bill nahi mila — clear reason do
        if invalid_seen:
            raise InvalidReferenceError("Reference number not found on PITC")

        if captcha_ocr_missing:
            logger.warning(
                "[%s] PITC CAPTCHA could not be solved for %s",
                normalized_disco.upper(),
                mask_reference(normalized_ref),
            )
            raise PitcCaptchaError("PITC CAPTCHA could not be solved (ddddocr missing or OCR failed)")

        if captcha_rejected:
            logger.warning(
                "[%s] PITC CAPTCHA rejected after %d attempts for %s",
                normalized_disco.upper(),
                CAPTCHA_MAX_ATTEMPTS,
                mask_reference(normalized_ref),
            )
            raise PitcCaptchaError(
                f"PITC CAPTCHA could not be solved after {CAPTCHA_MAX_ATTEMPTS} attempts"
            )

        if captcha_seen:
            logger.warning(
                "[%s] PITC CAPTCHA required for %s; live fetch blocked",
                normalized_disco.upper(),
                mask_reference(normalized_ref),
            )
            raise PitcCaptchaError("PITC now requires an image CAPTCHA for live bill fetch")

        if _is_invalid_reference_response(last_html):
            raise InvalidReferenceError("Reference number not found on PITC")

        logger.info(
            "[%s] No bill page returned for %s; treating as invalid reference",
            normalized_disco.upper(),
            mask_reference(normalized_ref),
        )
        raise InvalidReferenceError("Reference number not found on PITC")

    except PitcUnreachableError:
        logger.warning(
            "pitc_fetch_timeout",
            extra={
                "disco": normalized_disco,
                "ref": masked_ref,
                "status": "budget_exceeded",
                "latency_ms": round((time.monotonic() - start_time) * 1000, 1),
            },
        )
        raise
    except requests.exceptions.SSLError as e:
        logger.error(
            "pitc_ssl_error",
            extra={
                "disco": normalized_disco,
                "ref": masked_ref,
                "status": "ssl_error",
                "error": type(e).__name__,
                "latency_ms": round((time.monotonic() - start_time) * 1000, 1),
            },
        )
        raise PitcUnreachableError("PITC SSL connection failed") from e
    except requests.exceptions.RequestException as e:
        logger.error(
            "pitc_unreachable",
            extra={
                "disco": normalized_disco,
                "ref": masked_ref,
                "status": "unreachable",
                "error": type(e).__name__,
                "latency_ms": round((time.monotonic() - start_time) * 1000, 1),
            },
        )
        raise PitcUnreachableError("PITC server is unreachable") from e


# ============================================================
# PARSE HELPERS
# ============================================================

_KNOWN_LABELS = {
    "REFERENCE NO", "REFERENCE NUMBER", "REF NO",
    "CONSUMER ID", "NAME & ADDRESS", "NAME AND ADDRESS", "NAME",
    "FEEDER", "FEEDER NAME", "SUB DIVISION", "SUB-DIVISION",
    "TARIFF", "TARIFF CATEGORY", "CATEGORY", "SAN LOAD", "SANCTIONED LOAD",
    "METER NO", "METER NUMBER", "METER STATUS", "STATUS",
    "PREVIOUS READING", "PRESENT READING", "CURRENT READING",
    "UNITS", "UNITS CONSUMED", "BILL MONTH", "BILLING MONTH",
    "DUE DATE", "READING DATE", "ISSUE DATE",
    "PAYABLE WITHIN DUE DATE", "PAYABLE AFTER DUE DATE",
    "CURRENT BILL", "GRAND TOTAL", "TOTAL CHARGES",
    "MONTH", "BILL (RS.)", "PAYMENT (RS.)",
}


def _clean_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _looks_like_label(value: str) -> bool:
    return _clean_text(value).upper().rstrip(":").strip() in _KNOWN_LABELS


def _is_label_like_value(value: str | None, tag=None) -> bool:
    """True agar text label ya Urdu label hai, actual value nahi."""
    if tag is not None:
        classes = " ".join(tag.get("class") or [])
        if re.search(r"ur-lbl|urdu|right-panel-ur", classes, re.I):
            return True
    text = _clean_text(value)
    if not text:
        return True
    if _looks_like_label(text):
        return True
    # Urdu-only label text (e.g. مہینہ بل) has no ASCII letters or digits.
    if not re.search(r"[A-Za-z0-9]", text):
        return True
    return False


def _get_val_from_label_rows(soup: BeautifulSoup, label: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(label)}\s*:?\s*$", re.I)
    label_tags = soup.find_all(
        ["span", "div"],
        class_=re.compile(r"(en-lbl|label-row|label)", re.I),
    )
    for tag in label_tags:
        text = _clean_text(tag.get_text(" ", strip=True))
        if not pattern.match(text):
            continue

        label_row = tag.find_parent("div", class_="label-row")
        if label_row:
            val = label_row.find_next_sibling("div", class_="val-space")
            if val:
                val_text = _clean_text(val.get_text(" ", strip=True))
                if not _is_label_like_value(val_text, val):
                    return val_text

        parent = tag.parent
        if parent:
            sib = parent.find_next_sibling("div", class_="val-space")
            if sib:
                val_text = _clean_text(sib.get_text(" ", strip=True))
                if not _is_label_like_value(val_text, sib):
                    return val_text
    return None


def _find_value_after_label(soup: BeautifulSoup, labels: list[str]) -> str | None:
    """Label ke value ko modern div layout aur table layout dono mein dhundo."""
    for label in labels:
        val = _get_val_from_label_rows(soup, label)
        if val:
            return val

    candidates = ["td", "th", "dt", "dd", "span", "div", "label", "p", "strong", "b"]
    for label in labels:
        escaped = re.escape(label)
        exact = re.compile(rf"^\s*{escaped}\s*[:,-]?\s*$", re.I)
        inline = re.compile(rf"^\s*{escaped}\s*[:,-]\s*(.+)$", re.I)

        for tag in soup.find_all(candidates):
            text = _clean_text(tag.get_text(" ", strip=True))
            if not text or len(text) > 250:
                continue

            inline_match = inline.match(text)
            if inline_match:
                value = inline_match.group(1).strip()
                if not _is_label_like_value(value):
                    return value

            if not exact.match(text):
                continue

            cell = tag if tag.name in ("td", "th") else tag.find_parent(["td", "th"])
            if cell:
                row = cell.find_parent("tr")
                next_cell = cell.find_next_sibling(["td", "th"])
                while next_cell is not None and not _clean_text(next_cell.get_text(" ", strip=True)):
                    next_cell = next_cell.find_next_sibling(["td", "th"])
                if next_cell is not None and next_cell.find_parent("tr") is row:
                    value = _clean_text(next_cell.get_text(" ", strip=True))
                    if not _is_label_like_value(value, next_cell):
                        return value

                if row:
                    cells = row.find_all(["td", "th"], recursive=False)
                    if cell in cells:
                        index = cells.index(cell)
                        next_row = row.find_next_sibling("tr")
                        if next_row:
                            next_cells = next_row.find_all(["td", "th"], recursive=False)
                            if index < len(next_cells):
                                value = _clean_text(next_cells[index].get_text(" ", strip=True))
                                if not _is_label_like_value(value):
                                    return value
                continue

            sib = tag.find_next_sibling()
            if sib is not None:
                value = _clean_text(sib.get_text(" ", strip=True))
                if value and len(value) <= 300 and not _is_label_like_value(value, sib):
                    return value

            parent = tag.parent
            if parent and parent.name not in ("body", "html"):
                sib = parent.find_next_sibling()
                if sib is not None:
                    contains_label = bool(
                        sib.find(class_=re.compile(r"label|ur-lbl|right-panel-en|urdu", re.I))
                    )
                    value = _clean_text(sib.get_text(" ", strip=True))
                    if (
                        not contains_label
                        and value
                        and len(value) <= 300
                        and not _is_label_like_value(value, sib)
                    ):
                        return value
    return None


def _get_val(soup: BeautifulSoup, label: str) -> str | None:
    """
    Label dhundho (jaise 'REFERENCE NO') aur uska value return karo.
    Modern div layout aur table layout dono support karta hai.
    """
    return _find_value_after_label(soup, [label])


def _get_modern_date_fields(soup: BeautifulSoup) -> dict:
    """Modern PITC layout se bill month aur dates nikalo (Urdu labels ignore karo)."""
    result = {}

    bm = soup.find("div", class_="right-main-val")
    if bm:
        value = _clean_text(bm.get_text(" ", strip=True))
        if not _is_label_like_value(value, bm):
            result["bill_month"] = value

    due = soup.find("div", class_="right-main-val--due")
    if due:
        value = _clean_text(due.get_text(" ", strip=True))
        if not _is_label_like_value(value, due):
            result["due_date"] = value

    for cell in soup.find_all("div", class_="right-grid-cell"):
        label = cell.find("span", class_="right-panel-en")
        val = cell.find("span", class_="right-panel-date-val")
        if not label or not val:
            continue
        lbl = _clean_text(label.get_text(" ", strip=True)).upper()
        value = _clean_text(val.get_text(" ", strip=True))
        if _is_label_like_value(value, val):
            continue
        if "READING" in lbl and not result.get("reading_date"):
            result["reading_date"] = value
        elif "ISSUE" in lbl and not result.get("issue_date"):
            result["issue_date"] = value

    return result


def _normalize_reference_value(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"\D", "", value)
    if len(digits) == 14:
        return digits
    return _clean_text(value)


def _get_charges_breakdown(soup: BeautifulSoup) -> dict:
    """
    charges-breakdown-card se values nikalo, plus table labels se summary values.
    """
    result = {}
    for card in soup.find_all("div", class_="charges-breakdown-card"):
        for row in card.find_all("div", class_="charges-bd-row"):
            label_span = row.find("span", class_="charges-bd-en")
            val_span = row.find("span", class_="charges-bd-val")
            if label_span and val_span:
                key = label_span.get_text(strip=True).lower().replace(" ", "_")
                result[key] = val_span.get_text(strip=True)

    summary_labels = {
        "payable_within_due_date": ["PAYABLE WITHIN DUE DATE", "WITHIN DUE DATE", "AMOUNT PAYABLE"],
        "payable_after_due_date": ["PAYABLE AFTER DUE DATE", "AFTER DUE DATE"],
        "current_bill": ["CURRENT BILL"],
        "grand_total": ["GRAND TOTAL"],
        "total_charges": ["TOTAL CHARGES"],
        "total_electricity_charges": ["TOTAL ELECTRICITY CHARGES"],
        "arrears": ["ARREARS", "ARREAR"],
        "payment_status": ["PAYMENT STATUS", "BILL STATUS"],
    }
    for key, labels in summary_labels.items():
        if result.get(key):
            continue
        value = _find_value_after_label(soup, labels)
        if value:
            result[key] = value

    # Payable card amount (modern layout)
    payable_card = soup.find(class_="payable-card-amount")
    if payable_card:
        value = _clean_text(payable_card.get_text(" ", strip=True))
        if value and not result.get("payable_within_due_date"):
            result["payable_within_due_date"] = value

    return result


_MONTH_RE = re.compile(r"^\s*([A-Za-z]{3,9})[\s\-/']*(\d{2}|\d{4})\s*$")

_HEADER_MAP = {
    "month": "month",
    "billmonth": "month",
    "billingmonth": "month",
    "status": "status",
    "units": "units",
    "unitsconsumed": "units",
    "bill": "bill",
    "billrs": "bill",
    "billamount": "bill",
    "payment": "payment",
    "paymentrs": "payment",
    "paymentamount": "payment",
}


def _norm_header(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _clean_text(text).lower())


def _is_month_token(text: str) -> bool:
    return bool(_MONTH_RE.match(_clean_text(text)))


def _to_number(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _clean_text(str(value)).replace(",", "")
    if text.upper() in ("", "-", "--", "N/A", "NA", "NULL"):
        return None
    text = re.sub(r"(?i)\b(?:rs\.?|pkr)\b|₨", "", text).strip()
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _to_int(value: str | None) -> int:
    number = _to_number(value)
    return int(number) if number is not None else 0


def _normalize_payment_status(value: str | None) -> str | None:
    text = _clean_text(value).upper()
    if not text:
        return None
    if re.search(r"\b(?:UNPAID|NOT\s+PAID|PENDING|OUTSTANDING|DUE)\b", text):
        return "UNPAID"
    if re.search(r"\b(?:PAID|CLEARED|RECEIVED)\b", text):
        return "PAID"
    if text == "U":
        return "UNPAID"
    if text == "P":
        return "PAID"
    return None


def _history_month_key(value: str | None) -> tuple[int, int] | None:
    months = {
        "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
        "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
    }
    text = _clean_text(value)
    match = re.match(r"^([A-Za-z]{3,9})[\s\-/']*(\d{2}|\d{4})$", text)
    if not match:
        return None
    month = months.get(match.group(1)[:3].upper())
    if not month:
        return None
    year_text = match.group(2)
    year = int(year_text) if len(year_text) == 4 else 2000 + int(year_text)
    return year, month


def _latest_history_payment_status(history: list[dict]) -> str | None:
    """Read the payment status from the latest history row."""
    if not history:
        return None
    indexed = list(enumerate(history))
    has_dates = any(_history_month_key(row.get("month")) for _, row in indexed)
    if has_dates:
        indexed.sort(
            key=lambda item: (
                _history_month_key(item[1].get("month")) or (-1, -1),
                item[0],
            ),
            reverse=True,
        )
    else:
        indexed.reverse()
    for _, row in indexed:
        status = _normalize_payment_status(row.get("status"))
        if status:
            return status
    return None


def _compute_arrears(payable_within, current_bill) -> int:
    payable = _to_number(payable_within)
    current = _to_number(current_bill)
    if payable is None or current is None:
        return 0
    return int(max(0, payable - current))


def _get_history_from_divs(soup: BeautifulSoup) -> list:
    history = []
    for row in soup.find_all("div", class_="history-row"):
        cells = row.find_all("div", class_="history-cell")
        if len(cells) >= 5:
            history.append({
                "month": _clean_text(cells[0].get_text(" ", strip=True)),
                "status": _clean_text(cells[1].get_text(" ", strip=True)),
                "units": _to_int(cells[2].get_text(" ", strip=True)),
                "bill": _to_int(cells[3].get_text(" ", strip=True)),
                "payment": _to_int(cells[4].get_text(" ", strip=True)),
            })
    return history


def _get_history_from_tables(soup: BeautifulSoup) -> list:
    """
    Table history parse karo:
    - side-by-side do tables (left 6 months + right 6 months)
    - ek hi table mein do header groups (10 columns)
    - header row: MONTH | STATUS | UNITS | BILL (RS.) | PAYMENT (RS.)
    """
    history = []
    seen = set()

    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            cells = tr.find_all(["td", "th"], recursive=False)
            if cells:
                rows.append(cells)
        if not rows:
            continue

        header_index = None
        header_keys = None
        for row_index, cells in enumerate(rows):
            texts = [_clean_text(c.get_text(" ", strip=True)) for c in cells]
            keys = [_HEADER_MAP.get(_norm_header(t)) for t in texts]
            month_positions = [i for i, k in enumerate(keys) if k == "month"]
            mapped_count = sum(1 for k in keys if k)
            if month_positions and mapped_count >= 2 and any(
                k in ("units", "bill", "payment") for k in keys
            ):
                header_index = row_index
                header_keys = keys
                break

        if header_index is None or header_keys is None:
            continue

        month_positions = [i for i, k in enumerate(header_keys) if k == "month"]
        groups = []
        for group_index, start in enumerate(month_positions):
            end = (
                month_positions[group_index + 1]
                if group_index + 1 < len(month_positions)
                else len(header_keys)
            )
            group_map = {}
            for i in range(start, end):
                key = header_keys[i]
                if key and key not in group_map:
                    group_map[key] = i
            if "month" in group_map and any(
                key in group_map for key in ("units", "bill", "payment")
            ):
                groups.append(group_map)

        if not groups:
            continue

        for cells in rows[header_index + 1:]:
            values = [_clean_text(c.get_text(" ", strip=True)) for c in cells]
            if not values:
                continue
            for group_map in groups:
                max_index = max(group_map.values())
                if len(values) <= max_index:
                    continue
                month_value = values[group_map["month"]]
                if not _is_month_token(month_value):
                    continue
                row = {
                    "month": month_value,
                    "status": values[group_map["status"]] if "status" in group_map else "",
                    "units": _to_int(values[group_map["units"]]) if "units" in group_map else 0,
                    "bill": _to_int(values[group_map["bill"]]) if "bill" in group_map else 0,
                    "payment": _to_int(values[group_map["payment"]]) if "payment" in group_map else 0,
                }
                key = _norm_header(month_value)
                if key in seen:
                    continue
                seen.add(key)
                history.append(row)

    return history


def _get_history(soup: BeautifulSoup) -> list:
    """Bill history parse karo (modern div rows, ya table / side-by-side tables)."""
    history = _get_history_from_divs(soup)
    seen = {_norm_header(row.get("month", "")) for row in history}
    for row in _get_history_from_tables(soup):
        key = _norm_header(row.get("month", ""))
        if key and key not in seen:
            seen.add(key)
            history.append(row)
    return history


def _parse_charges_textarea(soup: BeautifulSoup) -> dict:
    """
    #charges_qr_text_1 textarea se additional details nikalo.
    """
    textarea = soup.find("textarea", id=re.compile(r"^charges_qr_text_"))
    if not textarea:
        return {}

    text = textarea.get_text(strip=False)
    result = {}

    patterns = {
        "variable_chrg": r"VARIABLE CHRG\s*:\s*(-?[\d.]+)",
        "fixed_chrg": r"FIXED CHRG\s*:\s*(-?[\d.]+)",
        "meter_rent": r"METER RENT\s*:\s*(-?[\d.]+)",
        "service_rent": r"SERVICE RENT\s*:\s*(-?[\d.]+)",
        "fc_sur": r"F\.C\.\s*SUR\s*:\s*(-?[\d.]+)",
        "qta": r"QTA\s*:\s*(-?[\d.]+)",
        "ed": r"ED\s*:\s*(-?[\d.]+)",
        "gst": r"GST\s*:\s*(-?[\d.]+)",
        "itax": r"ITAX\s*:\s*(-?[\d.]+)",
        "fpa_energy": r"FPA_ENERGY\s*:\s*(-?[\d.]+)",
        "connection_date": r"CONN DATE\s*:\s*([\d-]+)",
        "san_load": r"SAN LOAD\s*:\s*(\d+)",
    }

    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if match:
            value_str = match.group(1)
            result[key] = value_str if "-" in value_str else float(value_str)

    return result


def parse_bill_html(html: str) -> dict | None:
    """
    Parse bill HTML into a structured dict.
    Handles both modern div layout and table layout.
    Never raises on malformed or unexpected HTML.
    """
    try:
        return _parse_bill_html_safe(html)
    except Exception as e:  # pragma: no cover - defensive parser guard
        logger.warning("[PARSER] Could not parse bill HTML: %s", e)
        return None


def _parse_bill_html_safe(html: str) -> dict | None:
    if not html or not _looks_like_bill_html(html):
        logger.info("[PARSER] Bill page not found (search or error page)")
        return None

    soup = BeautifulSoup(html, "lxml")

    # 1. Consumer details
    reference_raw = _get_val(soup, "REFERENCE NO") or _find_value_after_label(
        soup, ["REFERENCE NUMBER", "REF NO"]
    )
    consumer = {
        "reference_no": _normalize_reference_value(reference_raw),
        "consumer_id": _find_value_after_label(soup, ["CONSUMER ID", "CUSTOMER ID"]),
        "name_address": _find_value_after_label(
            soup, ["NAME & ADDRESS", "NAME AND ADDRESS", "CONSUMER NAME", "NAME"]
        ),
        "feeder": _find_value_after_label(soup, ["FEEDER", "FEEDER NAME"]),
        "sub_division": _find_value_after_label(soup, ["SUB DIVISION", "SUB-DIVISION"]),
        "tariff": _find_value_after_label(soup, ["TARIFF"]),
        "san_load": _find_value_after_label(soup, ["SAN LOAD", "SANCTIONED LOAD"]),
        "status": _find_value_after_label(soup, ["METER STATUS", "STATUS"]),
    }

    # 2. Meter info
    meter = {
        "meter_no": _find_value_after_label(soup, ["METER NO", "METER NUMBER"]),
        "previous_reading": _find_value_after_label(soup, ["PREVIOUS READING", "PREVIOUS"]),
        "present_reading": _find_value_after_label(
            soup, ["PRESENT READING", "CURRENT READING", "PRESENT"]
        ),
        "units": _find_value_after_label(soup, ["UNITS", "UNITS CONSUMED"]),
    }

    # 3. Bill charges breakdown
    charges = _get_charges_breakdown(soup)

    # 4. Dates, bill month, payable amounts (modern layout selectors first)
    modern_dates = _get_modern_date_fields(soup)
    bill_month = modern_dates.get("bill_month") or _find_value_after_label(
        soup, ["BILL MONTH", "BILLING MONTH"]
    )
    reading_date = modern_dates.get("reading_date") or _find_value_after_label(
        soup, ["READING DATE"]
    )
    issue_date = modern_dates.get("issue_date") or _find_value_after_label(
        soup, ["ISSUE DATE"]
    )
    due_date = modern_dates.get("due_date") or _find_value_after_label(
        soup, ["DUE DATE"]
    )
    payable_within = _find_value_after_label(
        soup, ["PAYABLE WITHIN DUE DATE", "WITHIN DUE DATE", "AMOUNT PAYABLE"]
    )
    payable_after = _find_value_after_label(
        soup, ["PAYABLE AFTER DUE DATE", "AFTER DUE DATE"]
    )

    if not payable_within:
        payable_within = charges.get("payable_within_due_date")
        if not payable_within:
            card = soup.find(class_="payable-card-amount")
            if card:
                payable_within = _clean_text(card.get_text(" ", strip=True))

    if payable_within and not charges.get("payable_within_due_date"):
        charges["payable_within_due_date"] = payable_within
    if payable_after and not charges.get("payable_after_due_date"):
        charges["payable_after_due_date"] = payable_after

    # 5. History
    history = _get_history(soup)

    # 6. Charges textarea (additional)
    extra = _parse_charges_textarea(soup)

    # Units ko int mein convert karo
    current_units = _to_int(meter["units"])

    # Current bill / grand total int
    current_bill_raw = charges.get("current_bill") or payable_within
    current_bill = _to_int(current_bill_raw)
    grand_total = _to_int(charges.get("grand_total") or payable_within)

    # Payment status and arrears
    bill_status_raw = (
        _find_value_after_label(soup, ["PAYMENT STATUS", "BILL STATUS"])
        or charges.get("payment_status")
    )
    payment_status = (
        _normalize_payment_status(bill_status_raw)
        or _latest_history_payment_status(history)
        or "UNKNOWN"
    )
    arrears = _compute_arrears(payable_within, current_bill_raw)

    return {
        "reference_no": consumer["reference_no"],
        "consumer_id": consumer["consumer_id"],
        "name": consumer["name_address"],
        "address": consumer["name_address"],
        "feeder": consumer["feeder"],
        "sub_division": consumer["sub_division"],
        "tariff": consumer["tariff"],
        "san_load": consumer["san_load"],
        "meter_no": meter["meter_no"],
        "previous_reading": meter["previous_reading"],
        "present_reading": meter["present_reading"],
        "current_units": current_units,
        "bill_month": bill_month,
        "reading_date": reading_date,
        "issue_date": issue_date,
        "due_date": due_date,
        "payable_within_due_date": payable_within,
        "payable_after_due_date": payable_after,
        "current_bill": current_bill,
        "grand_total": grand_total,
        "payment_status": payment_status,
        "arrears": arrears,
        "charges": charges,
        "extra": extra,
        "history": history,
    }
