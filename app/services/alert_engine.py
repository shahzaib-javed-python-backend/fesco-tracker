import json
import logging
from copy import deepcopy
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

_TARIFF_CONFIG_PATH = Path(__file__).resolve().parent.parent / "tariffs.json"

DEFAULT_TARIFF_CONFIG = {
    "version": "2026-01",
    "currency": "PKR",
    "protected_consumer_limit_units": 200,
    "warning_buffer_units": 10,
    "critical_usage_threshold_units": 300,
    "slab_proximity_units": 30,
    "slabs": [
        {"name": "Slab 1", "min": 1, "max": 100, "rate": 22.0},
        {"name": "Slab 2", "min": 101, "max": 200, "rate": 30.0},
        {"name": "Slab 3", "min": 201, "max": 300, "rate": 37.0},
        {"name": "Slab 4", "min": 301, "max": 400, "rate": 43.0},
        {"name": "Slab 5", "min": 401, "max": 9999, "rate": 48.0},
    ],
}


def _normalize_tariff_config(data) -> dict | None:
    """Validate tariff data and return a normalized config, or None if invalid."""
    if not isinstance(data, dict):
        return None
    try:
        protected = int(data["protected_consumer_limit_units"])
        warning_buffer = int(data.get("warning_buffer_units", 10))
        critical = int(data.get("critical_usage_threshold_units", 300))
        proximity = int(data.get("slab_proximity_units", 30))
        slabs_raw = data["slabs"]
        if (
            protected <= 0
            or warning_buffer < 0
            or warning_buffer >= protected
            or critical < protected
            or proximity < 0
            or not isinstance(slabs_raw, list)
            or not slabs_raw
        ):
            return None

        slabs = []
        for slab in slabs_raw:
            if not isinstance(slab, dict):
                return None
            name = str(slab.get("name") or "").strip()
            min_units = int(slab["min"])
            max_units = int(slab["max"])
            rate = float(slab["rate"])
            if not name or min_units < 0 or max_units < min_units or rate < 0:
                return None
            slabs.append({
                "name": name,
                "min": min_units,
                "max": max_units,
                "rate": rate,
            })

        slabs.sort(key=lambda item: item["min"])
        return {
            "version": str(data.get("version") or DEFAULT_TARIFF_CONFIG["version"]),
            "currency": str(data.get("currency") or DEFAULT_TARIFF_CONFIG["currency"]),
            "protected_consumer_limit_units": protected,
            "warning_buffer_units": warning_buffer,
            "critical_usage_threshold_units": critical,
            "slab_proximity_units": proximity,
            "slabs": slabs,
        }
    except (KeyError, TypeError, ValueError):
        return None


def load_tariff_config(path: str | Path | None = None) -> dict:
    """Load tariff config from JSON; fall back to safe defaults on any error."""
    config_path = Path(path) if path is not None else _TARIFF_CONFIG_PATH
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        config = _normalize_tariff_config(data)
        if config is not None:
            return config
        logger.warning("Invalid tariff config at %s; using defaults", config_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning("Could not load tariff config at %s: %s", config_path, e)
    return deepcopy(DEFAULT_TARIFF_CONFIG)


TARIFF_CONFIG = load_tariff_config()


def check_unit_alert(units: int) -> dict:
    protected_limit = TARIFF_CONFIG["protected_consumer_limit_units"]
    safe_max = protected_limit - TARIFF_CONFIG["warning_buffer_units"]
    critical_threshold = TARIFF_CONFIG["critical_usage_threshold_units"]
    if units <= safe_max:
        return {
            "status": "safe",
            "message": f"Safe zone. You have used {units} units.",
            "color": "green",
        }
    elif units <= protected_limit:
        return {
            "status": "warning",
            "message": f"Warning! {units} units - close to {protected_limit}.",
            "color": "orange",
        }
    elif units <= critical_threshold:
        return {
            "status": "danger",
            "message": f"Alert! {units} units - crossed {protected_limit}.",
            "color": "red",
        }
    else:
        return {
            "status": "critical",
            "message": f"Critical! {units} units - crossed {critical_threshold}, bill is very high!",
            "color": "darkred",
        }

def get_units_stats(history: list) -> dict:
    """History se units ke statistics nikalta hai."""
    # 🛑 CRASH FIX: Agar history khali ho to yahin se safe default data return karo
    if not history:
        return {
            "average_units": 0.0,
            "max_units": 0,
            "min_units": 0,
            "total_months": 0,
            "total_units": 0,
        }

    units_list = [item["units"] for item in history]

    total = sum(units_list)
    count = len(units_list)
    
    # Extra check safety ke liye
    average = total / count if count > 0 else 0.0
    maximum = max(units_list) if units_list else 0
    minimum = min(units_list) if units_list else 0

    return {
        "average_units": round(average, 2),
        "max_units": maximum,
        "min_units": minimum,
        "total_months": count,
        "total_units": total,
    }

def predict_monthly_units(current_units: int, reading_date: date) -> dict:
    """
    Current units aur reading date se month-end prediction.
    
    Formula:
    - days_passed = today - reading_date
    - daily_avg = current_units / days_passed
    - predicted = daily_avg * 30
    """
    today = date.today()
    days_passed = (today - reading_date).days

    if days_passed <= 0:
        return {
            "days_passed": 0,
            "daily_average": 0,
            "predicted_units": current_units,
            "message": "Reading date has not arrived yet.",
        }

    daily_avg = current_units / days_passed
    predicted = daily_avg * 30

    return {
        "days_passed": days_passed,
        "daily_average": round(daily_avg, 2),
        "predicted_units": round(predicted, 0),
    }

def smart_alert(current_units: int, predicted_units: float) -> dict:
    """
    Current aur predicted units dono dekh ke alert deta hai.
    
    Rules:
    - Agar current safe hai lekin prediction 200+ hai → "early warning"
    - Agar dono danger hain → "critical"
    """
    current_alert = check_unit_alert(current_units)

    # Agar current hi danger hai, to wahi return karo
    if current_alert["status"] in ("danger", "critical"):
        return current_alert

    # Agar prediction danger hai lekin current safe
    if predicted_units > TARIFF_CONFIG["protected_consumer_limit_units"]:
        return {
            "status": "early_warning",
            "message": f"Early Warning! You have used {current_units} units so far, but at this pace you may reach {int(predicted_units)} units.",
            "color": "orange",
        }

    return current_alert

def compare_with_last_year(history: list, current_units: int, current_month: str) -> dict | None:
    """
    Current bill ke units ko pichle saal ke same month se compare karta hai.
    
    current_units: aaj ka actual units (bill se)
    current_month: "AUG 26" (bill se)
    history: 12-month ki list
    """
    if not history:
        return None

    # Current month ka naam nikalo — "AUG 26" -> "AUG"
    month_name = current_month.split()[0].upper() if current_month else None
    if not month_name:
        return None

    # History mein wahi month pichle saal ka dhundo
    # Jaise "AUG 26" current hai to "Aug25" dhundo
    last_year_entry = None
    for entry in history:
        # Entry format: "Aug25" — month + 2-digit year
        if len(entry["month"]) >= 5:
            entry_month = entry["month"][:3].upper()
            entry_year = entry["month"][3:]  # "25" for Aug25
            
            # Same month, previous year
            if entry_month == month_name and entry_year != current_month.split()[-1]:
                last_year_entry = entry
                break

    if not last_year_entry:
        return None

    last_year_units = last_year_entry["units"]
    if last_year_units == 0:
        return None

    change_pct = ((current_units - last_year_units) / last_year_units) * 100

    if change_pct > 5:
        direction = "up"
        message = f"⚠️ Your consumption for {current_month} is {abs(change_pct):.1f}% higher than last year ({last_year_entry['month']})."
        color = "orange"
    elif change_pct < -5:
        direction = "down"
        message = f"✅ Great job! Your consumption for {current_month} is {abs(change_pct):.1f}% lower than last year ({last_year_entry['month']})."
        color = "green"
    else:
        direction = "same"
        message = f"ℹ️ Your consumption is close to last year ({last_year_entry['month']})."
        color = "blue"

    return {
        "current_month": current_month,
        "current_units": current_units,
        "last_year_month": last_year_entry["month"],
        "last_year_units": last_year_units,
        "change_percent": round(change_pct, 1),
        "direction": direction,
        "message": message,
        "color": color,
    }

def _units_label(count: int) -> str:
    """Return '1 unit' for one, 'N units' otherwise."""
    return f"{count} unit" if count == 1 else f"{count} units"


def calculate_slab_savings(current_units: int) -> dict:
    """
    Current units ke hisaab se slab savings ka hint deta hai.
    User ko batata hai:
    - Current slab
    - Agle slab tak kitne units door
    - Kitna bacha sakta hai
    """
    slabs = TARIFF_CONFIG["slabs"]
    proximity_units = TARIFF_CONFIG["slab_proximity_units"]

    if current_units <= 0:
        return {
            "type": "none",
            "current_slab": "No usage",
            "message": "Units are 0. No slab savings hint.",
            "color": "green",
        }

    # Current slab dhundo (sab positive units cover hote hain)
    if current_units >= slabs[-1]["min"]:
        current_slab_idx = len(slabs) - 1
    else:
        current_slab_idx = None
        for i, slab in enumerate(slabs):
            if slab["min"] <= current_units <= slab["max"]:
                current_slab_idx = i
                break

    if current_slab_idx is None:
        current_slab_idx = 0
    current_slab = slabs[current_slab_idx]

    # Agar user last slab mein hai
    if current_slab_idx == len(slabs) - 1:
        return {
            "type": "max",
            "current_slab": current_slab["name"],
            "message": f"⚠️ You are in the highest slab ({current_slab['name']}). Every extra unit costs Rs {current_slab['rate']}. Using fewer units can save you a lot.",
            "color": "orange",
        }

    # Next slab
    next_slab = slabs[current_slab_idx + 1]

    # Current slab ka max threshold
    threshold = current_slab["max"]

    # Rate difference
    rate_diff = next_slab["rate"] - current_slab["rate"]

    # User kitna door hai threshold se
    units_to_go = threshold - current_units  # Next slab mein jane ke liye

    # Agar user proximity threshold ke andar hai (next slab mein jane wala hai)
    if units_to_go <= proximity_units and units_to_go > 0:
        # Warning: Next slab mein jane wala hai
        potential_extra_cost = units_to_go * rate_diff
        return {
            "type": "warning",
            "current_slab": current_slab["name"],
            "threshold": threshold,
            "units_to_go": units_to_go,
            "message": f"⚠️ You are only {_units_label(units_to_go)} away from {_units_label(threshold)}! If you use {_units_label(units_to_go)} more, you will move to {next_slab['name']} — each extra unit will cost Rs {rate_diff:.0f} more. Use {_units_label(units_to_go)} fewer to save about Rs {int(potential_extra_cost)}.",
            "savings_rs": int(potential_extra_cost),
            "color": "orange",
        }

    # Agar user threshold ke qareeb hai (recently crossed)
    prev_slab = slabs[current_slab_idx - 1] if current_slab_idx > 0 else None
    if prev_slab:
        units_over = current_units - prev_slab["max"]
        if units_over <= proximity_units and units_over > 0:
            # Recently crossed previous threshold
            prev_rate_diff = current_slab["rate"] - prev_slab["rate"]
            extra_cost = units_over * prev_rate_diff
            return {
                "type": "hint",
                "current_slab": current_slab["name"],
                "threshold": prev_slab["max"],
                "units_over": units_over,
                "message": f"You are in {current_slab['name']}, {_units_label(units_over)} above {_units_label(prev_slab['max'])}. Each of these units costs Rs {prev_rate_diff:.0f} more; using fewer units can save about Rs {int(extra_cost)}.",
                "savings_rs": int(extra_cost),
                "color": "orange",
            }

    message = f"You are in {current_slab['name']}. {next_slab['name']} starts from {_units_label(threshold + 1)}."
    if units_to_go > 0:
        message += f" {_units_label(units_to_go)} left until the next slab."

    return {
        "type": "info",
        "current_slab": current_slab["name"],
        "threshold": threshold,
        "units_to_go": units_to_go,
        "message": message,
        "color": "blue",
    }
