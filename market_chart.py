"""Local validation/loading helpers for the published GC=F OHLC chart."""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

ROOT = Path(__file__).resolve().parent
CHART_PATH = ROOT / "chart_data.json"
REQUIRED_ARRAYS = ("dates", "open", "high", "low", "close")
MIN_CHART_ROWS = 450
MAX_CHART_ROWS = 500


class ChartDataError(ValueError):
    """Invalid or unavailable published chart history."""


def validate_chart_payload(payload: Any) -> pd.DataFrame:
    if not isinstance(payload, Mapping):
        raise ChartDataError("chart_data.json must contain a JSON object")
    arrays = {}
    for key in REQUIRED_ARRAYS:
        value = payload.get(key)
        if not isinstance(value, list):
            raise ChartDataError(f"{key} must be an array")
        arrays[key] = value
    lengths = {len(values) for values in arrays.values()}
    if len(lengths) != 1:
        raise ChartDataError("OHLC arrays must have equal lengths")
    length = next(iter(lengths), 0)
    if length < MIN_CHART_ROWS or length > MAX_CHART_ROWS:
        raise ChartDataError(f"Chart history must contain {MIN_CHART_ROWS} to {MAX_CHART_ROWS} sessions")
    if payload.get("symbol") != "GC=F":
        raise ChartDataError("Chart symbol must be GC=F")
    if not isinstance(payload.get("source"), str) or not payload["source"].strip():
        raise ChartDataError("Chart source metadata is missing")
    updated = payload.get("updated_at_utc")
    if not isinstance(updated, str) or not updated.strip():
        raise ChartDataError("Chart update timestamp is missing")
    try:
        parsed_updated = datetime.fromisoformat(updated.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ChartDataError("Chart update timestamp is invalid") from exc
    if parsed_updated.tzinfo is None:
        raise ChartDataError("Chart update timestamp must include a timezone")

    parsed_dates: list[date] = []
    for text in arrays["dates"]:
        if not isinstance(text, str):
            raise ChartDataError("Chart dates must be ISO date strings")
        try:
            parsed_dates.append(date.fromisoformat(text))
        except ValueError as exc:
            raise ChartDataError(f"Invalid chart date: {text}") from exc
    if any(right <= left for left, right in zip(parsed_dates, parsed_dates[1:])):
        raise ChartDataError("Chart dates must be strictly ascending and unique")

    numeric: dict[str, list[float]] = {key: [] for key in ("open", "high", "low", "close")}
    for index, trading_date in enumerate(parsed_dates):
        bar: dict[str, float] = {}
        for key in numeric:
            value = arrays[key][index]
            if isinstance(value, bool):
                raise ChartDataError(f"{key} values must be numeric")
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ChartDataError(f"{key} values must be numeric") from exc
            if not math.isfinite(number) or number <= 0:
                raise ChartDataError(f"{key} values must be finite and positive")
            numeric[key].append(number)
            bar[key] = number
        if bar["low"] > min(bar["open"], bar["close"]) or bar["high"] < max(bar["open"], bar["close"]):
            raise ChartDataError(f"Invalid OHLC ordering on {trading_date.isoformat()}")
        if bar["low"] > bar["high"]:
            raise ChartDataError(f"Low exceeds high on {trading_date.isoformat()}")

    return pd.DataFrame({"date": parsed_dates, **numeric})


def load_chart_data(path: Path = CHART_PATH) -> tuple[dict[str, Any], pd.DataFrame]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ChartDataError(f"Chart history is unavailable: {exc}") from exc
    return payload, validate_chart_payload(payload)
