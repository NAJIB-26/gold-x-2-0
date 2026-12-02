"""Refresh the publishable market snapshot and GC=F daily OHLC history."""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import pandas as pd

import data_store
from data_fetcher import fetch_live_data

try:
    import yfinance as yf  # type: ignore[reportMissingImports]
except Exception:  # pragma: no cover - requirements install yfinance in CI
    yf = None

ROOT = Path(__file__).resolve().parent
MAX_SNAPSHOT_AGE = timedelta(hours=6)
MAX_FUTURE_SKEW = timedelta(minutes=10)
MAX_CHART_ROWS = 500
MIN_CHART_ROWS = 450
MAX_PRICE_GAP = 0.05
REQUIRED_MODEL_KEYS = ("current_price", "price_change", "dxy_change", "sp500_change_5d", "vix")
OHLC_COLUMNS = ("Open", "High", "Low", "Close")


class RefreshError(RuntimeError):
    """Raised when a complete, fresh dataset cannot be produced safely."""


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise RefreshError("Snapshot has no valid updated_at_utc timestamp")
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RefreshError(f"Invalid snapshot timestamp: {text}") from exc
    if parsed.tzinfo is None:
        raise RefreshError("Snapshot timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _finite_number(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool):
        raise RefreshError(f"{label} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RefreshError(f"{label} must be numeric") from exc
    if not math.isfinite(number) or (positive and number <= 0):
        raise RefreshError(f"{label} must be finite" + (" and positive" if positive else ""))
    return number


def _json_safe(value: Any, label: str = "snapshot") -> Any:
    """Convert NumPy/Pandas scalars and reject non-finite values recursively."""
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item, f"{label}.{key}") for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, f"{label}[]") for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RefreshError(f"{label} contains NaN or Infinity")
        return value
    if value is None:
        return None
    raise RefreshError(f"{label} contains unsupported value {type(value).__name__}")


def validate_snapshot(snapshot: Any, now: datetime | None = None) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise RefreshError("fetch_live_data() returned no snapshot")
    if snapshot.get("storage_status") != "fresh" or snapshot.get("data_quality") == "cached":
        raise RefreshError("Refusing to publish a cached snapshot")

    timestamp = _parse_timestamp(snapshot.get("updated_at_utc"))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = now.astimezone(timezone.utc) - timestamp
    if age > MAX_SNAPSHOT_AGE:
        raise RefreshError(f"Snapshot is stale ({age} old; maximum is {MAX_SNAPSHOT_AGE})")
    if age < -MAX_FUTURE_SKEW:
        raise RefreshError("Snapshot timestamp is too far in the future")

    if snapshot.get("data_quality") not in {"live", "partial", "fallback"}:
        raise RefreshError(f"Unrecognized snapshot quality: {snapshot.get('data_quality')!r}")
    source = snapshot.get("data_source")
    if not isinstance(source, str) or not source.strip():
        raise RefreshError("Snapshot source is missing")
    field_sources = snapshot.get("data_sources")
    if not isinstance(field_sources, dict) or not isinstance(field_sources.get("current_price"), str):
        raise RefreshError("Snapshot is missing per-field source metadata")
    if not field_sources["current_price"].strip():
        raise RefreshError("Gold price source is empty")
    for key in REQUIRED_MODEL_KEYS:
        _finite_number(snapshot.get(key), key, positive=(key == "current_price"))

    safe = _json_safe(snapshot)
    details = dict(safe.pop("data_sources"))
    details.update({
        "snapshot": source,
        "quality": snapshot["data_quality"],
        "chart": "Yahoo Finance GC=F futures",
        "model_assumption_features": "قيم افتراضية ثابتة؛ ليست بيانات سوق مباشرة",
    })
    safe["sources"] = details
    safe["updated_at_utc"] = timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")
    safe["updated_at"] = timestamp.astimezone().isoformat(timespec="seconds")
    return safe


def fetch_gold_history() -> pd.DataFrame:
    """Fetch two years of unadjusted daily GC=F bars, without API credentials."""
    if yf is None:
        raise RefreshError("yfinance is unavailable")
    frame = yf.download(
        "GC=F",
        period="2y",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=False,
        timeout=20,
    )
    if frame is None or frame.empty:
        raise RefreshError("Yahoo Finance returned no GC=F history")
    return frame


def validate_history(frame: Any, now: datetime | None = None) -> dict[str, list[Any]]:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise RefreshError("Historical GC=F data is missing or empty")
    normalized = frame.copy()
    if isinstance(normalized.columns, pd.MultiIndex):
        # Yahoo may return either (field, ticker) or (ticker, field).
        for level in range(normalized.columns.nlevels):
            labels = {str(item).title() for item in normalized.columns.get_level_values(level)}
            if set(OHLC_COLUMNS).issubset(labels):
                normalized.columns = normalized.columns.get_level_values(level)
                break
    normalized.columns = [str(column).title() for column in normalized.columns]
    missing = [column for column in OHLC_COLUMNS if column not in normalized.columns]
    if missing:
        raise RefreshError(f"GC=F history is missing OHLC columns: {', '.join(missing)}")

    dates = pd.to_datetime(normalized.index, errors="coerce", utc=True)
    if dates.isna().any():
        raise RefreshError("GC=F history contains invalid dates")
    date_values = [stamp.date() for stamp in dates]
    if len(set(date_values)) != len(date_values):
        raise RefreshError("GC=F history contains duplicate trading dates")
    if date_values != sorted(date_values):
        raise RefreshError("GC=F history dates are not strictly ascending")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    today = now.astimezone(timezone.utc).date()
    if date_values[-1] > today:
        raise RefreshError("GC=F history contains a future trading date")
    if date_values[0] < today - timedelta(days=740):
        raise RefreshError("GC=F history begins outside the requested two-year range")
    if date_values[-1] < today - timedelta(days=14):
        raise RefreshError("GC=F history is stale; no recent daily session is available")
    if len(date_values) < MIN_CHART_ROWS:
        raise RefreshError(f"At least {MIN_CHART_ROWS} valid GC=F sessions are required")

    values: dict[str, list[float]] = {column.lower(): [] for column in OHLC_COLUMNS}
    for position, trading_date in enumerate(date_values):
        bar = {
            column.lower(): _finite_number(normalized.iloc[position][column], f"{trading_date} {column}", positive=True)
            for column in OHLC_COLUMNS
        }
        if bar["low"] > min(bar["open"], bar["close"]) or bar["high"] < max(bar["open"], bar["close"]):
            raise RefreshError(f"Invalid OHLC ordering on {trading_date}")
        if bar["low"] > bar["high"]:
            raise RefreshError(f"Low exceeds high on {trading_date}")
        for name in values:
            values[name].append(bar[name])

    limit = min(len(date_values), MAX_CHART_ROWS)
    return {
        "dates": [item.isoformat() for item in date_values[-limit:]],
        "open": values["open"][-limit:],
        "high": values["high"][-limit:],
        "low": values["low"][-limit:],
        "close": values["close"][-limit:],
    }


def build_chart_payload(history: dict[str, list[Any]], updated_at_utc: str) -> dict[str, Any]:
    return {
        **history,
        "symbol": "GC=F",
        "interval": "1d",
        "source": "Yahoo Finance (yfinance)",
        "updated_at_utc": updated_at_utc,
    }


def _stage_file(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=f".{path.name}.", dir=path.parent, delete=False) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        return Path(handle.name)


def _atomic_write_many(payloads: Mapping[Path, bytes]) -> None:
    staged: dict[Path, Path] = {}
    previous: dict[Path, bytes | None] = {}
    replaced: list[Path] = []
    try:
        for target, content in payloads.items():
            previous[target] = target.read_bytes() if target.exists() else None
            staged[target] = _stage_file(target, content)
        for target, temporary in staged.items():
            os.replace(temporary, target)
            replaced.append(target)
    except Exception:
        # Restore already-replaced destinations if a later replace failed.
        for target in reversed(replaced):
            old_content = previous[target]
            if old_content is None:
                target.unlink(missing_ok=True)
            else:
                restore = _stage_file(target, old_content)
                os.replace(restore, target)
        raise
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def _encode_json(payload: Mapping[str, Any]) -> bytes:
    try:
        return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RefreshError(f"Cannot serialize publishable data: {exc}") from exc


def refresh_files(
    output_dir: Path = ROOT,
    *,
    snapshot_fetcher: Callable[[], Any] = fetch_live_data,
    history_fetcher: Callable[[], Any] = fetch_gold_history,
    now: datetime | None = None,
) -> tuple[Path, Path]:
    """Refresh output files transactionally, rolling back the internal cache on error."""
    output_dir = Path(output_dir)
    cache_path = data_store.data_file_path()
    old_cache = cache_path.read_bytes() if cache_path.exists() else None
    try:
        snapshot = validate_snapshot(snapshot_fetcher(), now=now)
        history = validate_history(history_fetcher(), now=now)
        gap = abs(float(snapshot["current_price"]) - history["close"][-1]) / history["close"][-1]
        if gap > MAX_PRICE_GAP:
            raise RefreshError(
                f"Snapshot gold price differs from the latest GC=F close by {gap:.1%} "
                f"(maximum {MAX_PRICE_GAP:.0%})"
            )
        chart_updated = now or datetime.now(timezone.utc)
        chart = build_chart_payload(
            history,
            chart_updated.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        data_path = output_dir / "data.json"
        chart_path = output_dir / "chart_data.json"
        _atomic_write_many({data_path: _encode_json(snapshot), chart_path: _encode_json(chart)})
        return data_path, chart_path
    except Exception:
        # fetch_live_data() writes the internal cache itself; undo that write on any failure.
        if old_cache is None:
            cache_path.unlink(missing_ok=True)
        else:
            restore_cache = _stage_file(cache_path, old_cache)
            os.replace(restore_cache, cache_path)
        raise


def main() -> int:
    try:
        paths = refresh_files()
    except Exception as exc:
        print(f"Market data refresh failed: {exc}")
        return 1
    print("Updated market data files:")
    for path in paths:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
