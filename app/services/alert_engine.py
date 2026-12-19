import json
import logging
import math
from copy import deepcopy
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

_TARIFF_CONFIG_PATH = Path(__file__).resolve().parent.parent / "tariffs.json"

DEFAULT_TARIFF_CONFIG = {
    "version": "2026-02-12",
    "effective_date": "2026-02-12",
    "currency": "PKR",
    "protected_consumer_limit_units": 200,
    "warning_buffer_units": 10,
    "critical_usage_threshold_units": 300,
    "slab_proximity_units": 30,
    "slabs": [
        {"name": "Slab 1", "min": 1, "max": 100, "rate": 22.44},
        {"name": "Slab 2", "min": 101, "max": 200, "rate": 28.91},
        {"name": "Slab 3", "min": 201, "max": 300, "rate": 33.10},
        {"name": "Slab 4", "min": 301, "max": 400, "rate": 36.46},
        {"name": "Slab 5", "min": 401, "max": 500, "rate": 38.95},
        {"name": "Slab 6", "min": 501, "max": 600, "rate": 40.22},
        {"name": "Slab 7", "min": 601, "max": 700, "rate": 41.85},
        {"name": "Slab 8", "min": 701, "max": 99999, "rate": 47.20},
    ],
    "protected_slabs": [
        {"name": "Protected Slab 1", "min": 1, "max": 100, "rate": 10.54},
        {"name": "Protected Slab 2", "min": 101, "max": 200, "rate": 13.01},
    ],
}


def _normalize_slabs(slabs_raw) -> list | None:
    if not isinstance(slabs_raw, list) or not slabs_raw:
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
    return slabs


def _normalize_tariff_config(data) -> dict | None:
    """Validate tariff data and return a normalized config, or None if invalid."""
    if not isinstance(data, dict):
        return None
    try:
        protected = int(data["protected_consumer_limit_units"])
        warning_buffer = int(data.get("warning_buffer_units", 10))
        critical = int(data.get("critical_usage_threshold_units", 300))
        proximity = int(data.get("slab_proximity_units", 30))
        if (
            protected <= 0
            or warning_buffer < 0
            or warning_buffer >= protected
            or critical < protected
            or proximity < 0
        ):
            return None

        slabs = _normalize_slabs(data["slabs"])
        if slabs is None:
            return None

        protected_slabs_raw = data.get("protected_slabs")
        protected_slabs = None
        if protected_slabs_raw is not None:
            protected_slabs = _normalize_slabs(protected_slabs_raw)
            if protected_slabs is None:
                return None

        return {
            "version": str(data.get("version") or DEFAULT_TARIFF_CONFIG["version"]),
            "effective_date": str(
                data.get("effective_date") or DEFAULT_TARIFF_CONFIG["effective_date"]
            ),
            "currency": str(data.get("currency") or DEFAULT_TARIFF_CONFIG["currency"]),
            "protected_consumer_limit_units": protected,
            "warning_buffer_units": warning_buffer,
            "critical_usage_threshold_units": critical,
            "slab_proximity_units": proximity,
            "slabs": slabs,
            "protected_slabs": protected_slabs,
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


def is_protected_consumer(history: list | None = None, current_units: int | None = None) -> bool:
    """Return True when the last six months (and current usage) stay <= the protected limit."""
    limit = TARIFF_CONFIG["protected_consumer_limit_units"]
    if current_units is not None and current_units > limit:
        return False
    if not isinstance(history, list) or not history:
        return False
    recent = history[-6:]
    try:
        units_list = [float(entry.get("units", 0)) for entry in recent]
    except (AttributeError, TypeError, ValueError):
        return False
    return all(units <= limit for units in units_list)


def _infer_effective_rate(current_units: int, current_bill: int | float | None) -> float | None:
    """Infer the real per-unit rate from the live bill: current_bill / units."""
    if current_bill is None or isinstance(current_bill, bool):
        return None
    try:
        units = float(current_units)
        amount = float(current_bill)
    except (TypeError, ValueError):
        return None
    if units <= 0 or amount <= 0:
        return None
    if not (math.isfinite(units) and math.isfinite(amount)):
        return None
    return round(amount / units, 2)


def _select_slabs(is_protected: bool, current_units: int) -> list:
    if is_protected:
        protected_slabs = TARIFF_CONFIG.get("protected_slabs") or []
        if protected_slabs and current_units <= protected_slabs[-1]["max"]:
            return protected_slabs
    return TARIFF_CONFIG["slabs"]


def calculate_slab_savings(
    current_units: int,
    current_bill: int | float | None = None,
    history: list | None = None,
) -> dict:
    """
    Current units ke hisaab se slab savings ka hint deta hai.
    Live bill amount ho to real effective per-unit rate (bill / units) use hota hai.
    Protected status last 6 months ke units se detect hota hai.
    """
    proximity_units = TARIFF_CONFIG["slab_proximity_units"]
    is_protected = is_protected_consumer(history, current_units)
    consumer_type = "protected" if is_protected else "unprotected"

    if current_units <= 0:
        return {
            "type": "none",
            "current_slab": "No usage",
            "message": "Units are 0. No slab savings hint.",
            "color": "green",
            "is_protected": is_protected,
            "consumer_type": consumer_type,
            "effective_rate": None,
            "rate_source": "none",
        }

    slabs = _select_slabs(is_protected, current_units)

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

    inferred_rate = _infer_effective_rate(current_units, current_bill)
    rate_source = "bill" if inferred_rate is not None else "tariffs"
    effective_rate = inferred_rate if inferred_rate is not None else current_slab["rate"]
    common = {
        "is_protected": is_protected,
        "consumer_type": consumer_type,
        "effective_rate": effective_rate,
        "rate_source": rate_source,
    }

    # Agar user last slab mein hai
    if current_slab_idx == len(slabs) - 1:
        if rate_source == "bill":
            message = (
                f"⚠️ You are in the highest slab ({current_slab['name']}). "
                f"Your bill shows about Rs {effective_rate:.2f} per unit. "
                "Using fewer units can save you a lot."
            )
        else:
            message = (
                f"⚠️ You are in the highest slab ({current_slab['name']}). "
                f"Every extra unit costs Rs {current_slab['rate']}. "
                "Using fewer units can save you a lot."
            )
        return {
            "type": "max",
            "current_slab": current_slab["name"],
            "message": message,
            "color": "orange",
            **common,
        }

    # Next slab
    next_slab = slabs[current_slab_idx + 1]

    # Current slab ka max threshold
    threshold = current_slab["max"]

    # Rate difference (fallback when live bill amount is unavailable)
    rate_diff = next_slab["rate"] - current_slab["rate"]

    # User kitna door hai threshold se
    units_to_go = threshold - current_units  # Next slab mein jane ke liye

    # Agar user proximity threshold ke andar hai (next slab mein jane wala hai)
    if units_to_go <= proximity_units and units_to_go > 0:
        if rate_source == "bill":
            potential_extra_cost = units_to_go * effective_rate
            message = (
                f"⚠️ You are only {_units_label(units_to_go)} away from {_units_label(threshold)}! "
                f"If you use {_units_label(units_to_go)} more, you will move to {next_slab['name']} — "
                f"each extra unit costs about Rs {effective_rate:.2f} based on your bill. "
                f"Use {_units_label(units_to_go)} fewer to save about Rs {int(potential_extra_cost)}."
            )
        else:
            potential_extra_cost = units_to_go * rate_diff
            message = (
                f"⚠️ You are only {_units_label(units_to_go)} away from {_units_label(threshold)}! "
                f"If you use {_units_label(units_to_go)} more, you will move to {next_slab['name']} — "
                f"each extra unit will cost Rs {rate_diff:.0f} more. "
                f"Use {_units_label(units_to_go)} fewer to save about Rs {int(potential_extra_cost)}."
            )
        return {
            "type": "warning",
            "current_slab": current_slab["name"],
            "threshold": threshold,
            "units_to_go": units_to_go,
            "message": message,
            "savings_rs": int(potential_extra_cost),
            "color": "orange",
            **common,
        }

    # Agar user threshold ke qareeb hai (recently crossed)
    prev_slab = slabs[current_slab_idx - 1] if current_slab_idx > 0 else None
    if prev_slab:
        units_over = current_units - prev_slab["max"]
        if units_over <= proximity_units and units_over > 0:
            if rate_source == "bill":
                extra_cost = units_over * effective_rate
                message = (
                    f"You are in {current_slab['name']}, {_units_label(units_over)} above "
                    f"{_units_label(prev_slab['max'])}. Each of these units costs about "
                    f"Rs {effective_rate:.2f} based on your bill; using fewer units can save "
                    f"about Rs {int(extra_cost)}."
                )
            else:
                prev_rate_diff = current_slab["rate"] - prev_slab["rate"]
                extra_cost = units_over * prev_rate_diff
                message = (
                    f"You are in {current_slab['name']}, {_units_label(units_over)} above "
                    f"{_units_label(prev_slab['max'])}. Each of these units costs Rs "
                    f"{prev_rate_diff:.0f} more; using fewer units can save about Rs {int(extra_cost)}."
                )
            return {
                "type": "hint",
                "current_slab": current_slab["name"],
                "threshold": prev_slab["max"],
                "units_over": units_over,
                "message": message,
                "savings_rs": int(extra_cost),
                "color": "orange",
                **common,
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
        **common,
    }


def advise_multi_meter(meters: list[dict]) -> dict:
    """Recommend how to split load across meters to stay within protected limits."""
    limit = TARIFF_CONFIG["protected_consumer_limit_units"]
    buffer = TARIFF_CONFIG["warning_buffer_units"]

    clean = []
    for index, meter in enumerate(meters, start=1):
        name = str(meter.get("name") or f"Meter {index}").strip() or f"Meter {index}"
        units = max(0, int(meter.get("units", 0)))
        headroom = max(0, limit - units)
        over_by = max(0, units - limit)
        if units > limit:
            status = "over"
        elif units >= limit - buffer:
            status = "warning"
        else:
            status = "safe"
        clean.append({
            "name": name,
            "units": units,
            "headroom": headroom,
            "over_by": over_by,
            "status": status,
        })

    count = len(clean)
    total = sum(m["units"] for m in clean)
    capacity = limit * count
    can_stay_protected = total <= capacity
    excess = max(0, total - capacity)

    transfers = []
    switch_from = None
    switch_to = None
    switch_after_units = 0
    units_to_shift = 0

    over_meters = [m for m in clean if m["units"] > limit]
    if over_meters:
        working = {m["name"]: m["units"] for m in clean}
        for source in sorted(over_meters, key=lambda m: m["over_by"], reverse=True):
            remaining = working[source["name"]] - limit
            targets = sorted(
                (m for m in clean if m["name"] != source["name"] and working[m["name"]] < limit),
                key=lambda m: limit - working[m["name"]],
                reverse=True,
            )
            for target in targets:
                if remaining <= 0:
                    break
                room = limit - working[target["name"]]
                shift = min(remaining, room)
                if shift <= 0:
                    continue
                transfers.append({
                    "from": source["name"],
                    "to": target["name"],
                    "units": shift,
                })
                working[source["name"]] -= shift
                working[target["name"]] += shift
                remaining -= shift
                units_to_shift += shift
        if transfers:
            switch_from = transfers[0]["from"]
            switch_to = transfers[0]["to"]
        else:
            switch_from = over_meters[0]["name"]

        parts = []
        if transfers:
            moves = ", ".join(
                f"{t['units']} units from {t['from']} to {t['to']}" for t in transfers
            )
            parts.append(f"Shift {moves} now to bring every meter to {limit} units or below.")
        if not can_stay_protected:
            parts.append(
                f"Total usage is {total} units, but {count} meters can keep only "
                f"{capacity} units protected. Reduce {excess} units or add another meter."
            )
        recommendation = " ".join(parts)
        color = "green" if can_stay_protected else "red"
    else:
        source = max(clean, key=lambda m: (m["units"], -m["headroom"]))
        others = [m for m in clean if m["name"] != source["name"]]
        target = max(others, key=lambda m: m["headroom"]) if others else source
        switch_from = source["name"]
        switch_to = target["name"]
        switch_after_units = max(0, limit - source["units"])
        if source["status"] == "warning":
            recommendation = (
                f"{source['name']} has {source['headroom']} units of room before the "
                f"{limit}-unit Protected limit. Switch new load to {target['name']} now. "
                f"{target['name']} can take {target['headroom']} more units."
            )
        else:
            recommendation = (
                f"{source['name']} can take {switch_after_units} more units before reaching the "
                f"{limit}-unit Protected limit. After that, switch new load to "
                f"{target['name']} (which has {target['headroom']} units of room)."
            )
        color = "orange" if source["status"] == "warning" else "green"

    for meter in clean:
        if meter["status"] == "over":
            meter["message"] = f"{meter['units']} units - {meter['over_by']} units over the {limit}-unit Protected limit."
        elif meter["status"] == "warning":
            meter["message"] = f"{meter['units']} units - {meter['headroom']} units of room left before {limit}."
        else:
            meter["message"] = f"{meter['units']} units - {meter['headroom']} units of room before {limit}."

    return {
        "protected_limit": limit,
        "total_units": total,
        "capacity_units": capacity,
        "can_stay_protected": can_stay_protected,
        "excess_units": excess,
        "switch_from": switch_from,
        "switch_to": switch_to,
        "switch_after_units": switch_after_units,
        "units_to_shift": units_to_shift,
        "transfers": transfers,
        "meters": clean,
        "recommendation": recommendation,
        "color": color,
    }
