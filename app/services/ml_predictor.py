import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression, Ridge
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import r2_score, mean_absolute_error
from datetime import datetime, timezone


# Trend models are preferred for next-month extrapolation.
_TREND_MODELS = ("linear", "ridge")


def _prepare_features(history: list) -> pd.DataFrame:
    """
    History ko features mein convert karo.
    Simple features — no data leakage.
    """
    df = pd.DataFrame(history)

    # Month string to date (Aug25 -> 2025-08-01)
    def month_to_date(m):
        try:
            month_str = m[:3]
            year_str = m[3:]
            year = f"20{year_str}" if len(year_str) == 2 else year_str
            return pd.to_datetime(f"{year}-{month_str}-01", format="%Y-%b-%d")
        except Exception:
            return pd.NaT

    df["date"] = df["month"].apply(month_to_date)
    df = df.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)

    # Features (no leakage): trend + Pakistani seasonal cycle.
    df["month_num"] = df["date"].dt.month
    df["is_summer"] = df["month_num"].isin([5, 6, 7, 8, 9]).astype(int)
    df["sin_month"] = np.sin(2 * np.pi * df["month_num"] / 12)
    df["cos_month"] = np.cos(2 * np.pi * df["month_num"] / 12)
    df["time_idx"] = range(len(df))

    return df


def _season_context(month_num: int) -> str:
    """Season label for a month in Pakistan (AC summer vs winter low)."""
    if month_num in (5, 6, 7, 8, 9):
        return "Peak Summer"
    if month_num in (11, 12, 1, 2):
        return "Winter Low"
    return "Shoulder Season"


def _train_models(df: pd.DataFrame) -> dict:
    """
    3 models train karo — saara data training ke liye use karo.
    Metrics training data pe calculate hote hain (in-sample).
    Random Forest comparison ke liye rehta hai, lekin best model
    Linear/Ridge mein se hi chuna jata hai.
    """
    feature_cols = [
        "time_idx",
        "month_num",
        "is_summer",
        "sin_month",
        "cos_month",
    ]

    X = df[feature_cols].values
    y = df["units"].values

    if len(X) < 3:
        return {"error": "Training ke liye kaafi data nahi (min 3 months)"}

    models = {
        "linear": LinearRegression(),
        "ridge": Ridge(alpha=1.0),
        "random_forest": RandomForestRegressor(
            n_estimators=100,
            max_depth=3,
            random_state=42,
            min_samples_split=2,
        ),
    }

    results = {}
    best_model = None
    best_score = -float("inf")
    best_name = None

    for name, model in models.items():
        try:
            # Saara data pe train karo
            model.fit(X, y)

            # Training data pe predict karo (in-sample metrics)
            y_pred = model.predict(X)
            r2 = float(r2_score(y, y_pred))
            mae = float(mean_absolute_error(y, y_pred))

            results[name] = {
                "in_sample_r2": round(r2, 3) if np.isfinite(r2) else None,
                "in_sample_mae": round(mae, 2) if np.isfinite(mae) else None,
            }

            # Sirf trend models best model ban sakte hain.
            if name in _TREND_MODELS and np.isfinite(r2) and r2 > best_score:
                best_score = r2
                best_model = model
                best_name = name
        except Exception as e:
            results[name] = {"error": str(e)}

    if best_model is None:
        return {"error": "Model training fail ho gayi"}

    return {
        "models": results,
        "best_model": best_name,
        "best_model_obj": best_model,
        "best_score": best_score,
        "feature_cols": feature_cols,
        "df_clean": df,
    }


def _yoy_growth_ratio(df: pd.DataFrame, lookback: int = 6) -> float:
    """Median recent year-over-year growth ratio (units / same month last year)."""
    units_by_date = dict(zip(df["date"], df["units"]))
    ratios = []
    for _, row in df.tail(lookback).iterrows():
        prior_date = row["date"] - pd.DateOffset(months=12)
        prior_units = units_by_date.get(prior_date)
        if prior_units and prior_units > 0:
            ratios.append(float(row["units"]) / float(prior_units))
    if not ratios:
        return 1.0
    return float(np.clip(np.median(ratios), 0.5, 2.0))


def _parse_bill_month(bill_month: str | None):
    """Parse a bill month label like 'NOV 26' or 'Nov26' to a date."""
    if not bill_month:
        return None
    text = str(bill_month).strip().replace(" ", "")
    if len(text) < 5:
        return None
    month_str = text[:3]
    year_str = text[3:]
    year = f"20{year_str}" if len(year_str) == 2 else year_str
    try:
        return pd.to_datetime(f"{year}-{month_str}-01", format="%Y-%b-%d")
    except Exception:
        return None


def _predict_next_month(
    df: pd.DataFrame,
    model,
    feature_cols: list,
    bill_month: str | None = None,
) -> dict:
    """
    Next month ki prediction karo — trendy + seasonal features ke saath.
    Agar 12+ months hain to same_month_last_year ko recent YoY growth se
    adjust kar ke model prediction ko anchor/blend karo.
    """
    last_row = df.iloc[-1]
    bill_date = _parse_bill_month(bill_month)
    if bill_date is not None:
        # Next month is the month AFTER the current bill month (e.g. NOV 26 -> Dec).
        next_date = bill_date + pd.DateOffset(months=1)
    else:
        next_date = last_row["date"] + pd.DateOffset(months=1)
    next_month_num = int(next_date.month)
    month_gap = (
        (next_date.year - last_row["date"].year) * 12
        + (next_date.month - last_row["date"].month)
    )
    time_idx_next = int(last_row["time_idx"]) + max(1, month_gap)

    next_features = {
        "time_idx": time_idx_next,
        "month_num": next_month_num,
        "is_summer": 1 if next_month_num in [5, 6, 7, 8, 9] else 0,
        "sin_month": float(np.sin(2 * np.pi * next_month_num / 12)),
        "cos_month": float(np.cos(2 * np.pi * next_month_num / 12)),
    }

    X_next = np.array([[next_features[col] for col in feature_cols]])
    model_prediction = float(model.predict(X_next)[0])
    prediction = model_prediction

    # Same month last year anchor (12+ months history).
    same_month_last_year = None
    if len(df) >= 12:
        ly_date = next_date - pd.DateOffset(months=12)
        ly_rows = df[df["date"] == ly_date]
        if not ly_rows.empty:
            same_month_last_year = float(ly_rows.iloc[-1]["units"])
            yoy_ratio = _yoy_growth_ratio(df)
            seasonal_anchor = same_month_last_year * yoy_ratio
            prediction = 0.6 * seasonal_anchor + 0.4 * model_prediction

    prediction = max(0.0, prediction)

    # Confidence interval (based on residuals)
    y_pred_train = model.predict(df[feature_cols].values)
    residuals = df["units"].values - y_pred_train
    std_residual = float(np.std(residuals))

    ci_lower = max(0, prediction - 1.96 * std_residual)
    ci_upper = prediction + 1.96 * std_residual

    # Next month ka naam
    month_names = {
        1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
        7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec",
    }

    return {
        "predicted_units": round(prediction, 2),
        "confidence_interval": {
            "lower": round(ci_lower, 2),
            "upper": round(ci_upper, 2),
        },
        "next_month_num": int(next_month_num),
        "next_month_name": month_names[next_month_num],
        "season_context": _season_context(next_month_num),
        "same_month_last_year": (
            round(same_month_last_year, 2)
            if same_month_last_year is not None
            else None
        ),
    }


def predict_with_ml(
    history: list,
    ref_no: str | None = None,
    bill_month: str | None = None,
) -> dict:
    """
    ML-based next month prediction. No model file is written to disk.
    R² and MAE are in-sample (training data) metrics.
    """
    if not history or len(history) < 6:
        return {"error": "ML prediction ke liye kam se kam 6 months chahiye"}

    try:
        # Features prepare karo
        df = _prepare_features(history)

        # Models train karo
        training = _train_models(df)
        if "error" in training:
            return training

        # Next month prediction
        prediction = _predict_next_month(
            training["df_clean"],
            training["best_model_obj"],
            training["feature_cols"],
            bill_month=bill_month,
        )

        return {
            "models_compared": training["models"],
            "best_model": training["best_model"],
            "best_in_sample_r2": round(training["best_score"], 3),
            "metric_type": "in_sample",
            "training_rows": len(training["df_clean"]),
            "prediction": prediction,
            "season_context": prediction["season_context"],
            "same_month_last_year": prediction["same_month_last_year"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    except Exception as e:
        return {"error": f"ML prediction failed: {str(e)}"}
