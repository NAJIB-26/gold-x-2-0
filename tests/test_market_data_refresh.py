from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import data_fetcher
import market_chart
import update_market_data as updater

FIXED_NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)


def snapshot(*, quality: str = "live", updated: str | None = None) -> dict:
    return {
        "current_price": 4200.0,
        "price_change": 0.001,
        "dxy_change": -0.002,
        "sp500_change_5d": 0.004,
        "vix": 18.5,
        "gold_change_5d": 0.012,
        "data_source": "Yahoo Finance",
        "data_quality": quality,
        "storage_status": "fresh" if quality != "cached" else "cached",
        "updated_at_utc": updated or "2026-12-03 00:00 UTC",
        "data_sources": {
            "current_price": "Yahoo Finance GC=F futures",
            "dxy_change": "FRED/DTWEXBGS",
            "sp500_change_5d": "Yahoo Finance ^IXIC (NASDAQ, not S&P 500)",
            "vix": "Yahoo Finance ^VIX",
            "fed_stance": "fixed default",
        },
    }


def history_frame() -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-02", periods=500)
    closes = [4000.0 + index * (215.0 / 499) for index in range(500)]
    return pd.DataFrame(
        {
            "Open": [value - 2.0 for value in closes],
            "High": [value + 5.0 for value in closes],
            "Low": [value - 5.0 for value in closes],
            "Close": closes,
        },
        index=dates,
    )


class RefreshTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.outputs = self.root / "publish"
        self.cache = self.root / "market_data.json"
        self.cache.write_text('{"old":"cache"}\n', encoding="utf-8")
        self.previous_cache = self.cache.read_bytes()
        self.old_data = self.outputs / "data.json"
        self.old_chart = self.outputs / "chart_data.json"
        self.outputs.mkdir()
        self.old_data.write_text('{"published":"old snapshot"}\n', encoding="utf-8")
        self.old_chart.write_text('{"published":"old chart"}\n', encoding="utf-8")

    def _fetcher(self, result: dict):
        def fetch():
            # Simulate fetch_live_data() writing its own cache before returning.
            self.cache.write_text('{"new":"internal cache"}\n', encoding="utf-8")
            return result

        return fetch

    def test_success_writes_flat_snapshot_and_bounded_ohlc_payload(self) -> None:
        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            data_path, chart_path = updater.refresh_files(
                self.outputs,
                snapshot_fetcher=self._fetcher(snapshot()),
                history_fetcher=history_frame,
                now=FIXED_NOW,
            )

        data = json.loads(data_path.read_text(encoding="utf-8"))
        chart = json.loads(chart_path.read_text(encoding="utf-8"))
        self.assertEqual(data["current_price"], 4200.0)
        self.assertEqual(data["sources"]["snapshot"], "Yahoo Finance")
        self.assertEqual(data["data_quality"], "live")
        self.assertEqual(chart["symbol"], "GC=F")
        self.assertEqual(chart["source"], "Yahoo Finance (yfinance)")
        self.assertEqual(len(chart["dates"]), 500)
        self.assertEqual(chart["dates"][-1], "2026-12-02")
        self.assertEqual({len(chart[key]) for key in ("dates", "open", "high", "low", "close")}, {500})
        self.assertEqual(data["sources"]["dxy_change"], "FRED/DTWEXBGS")
        self.assertIn("not S&P 500", data["sources"]["sp500_change_5d"])
        self.assertIn("fixed default", data["sources"]["fed_stance"])
        self.assertEqual(self.cache.read_text(encoding="utf-8"), '{"new":"internal cache"}\n')

    def test_stale_snapshot_restores_cache_and_keeps_published_files(self) -> None:
        stale = snapshot(updated="2026-12-02 12:00 UTC")
        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            with self.assertRaises(updater.RefreshError):
                updater.refresh_files(
                    self.outputs,
                    snapshot_fetcher=self._fetcher(stale),
                    history_fetcher=history_frame,
                    now=FIXED_NOW,
                )
        self.assertEqual(self.cache.read_bytes(), self.previous_cache)
        self.assertEqual(self.old_data.read_text(encoding="utf-8"), '{"published":"old snapshot"}\n')
        self.assertEqual(self.old_chart.read_text(encoding="utf-8"), '{"published":"old chart"}\n')

    def test_cached_snapshot_is_rejected_even_with_recent_timestamp(self) -> None:
        cached = snapshot(quality="cached")
        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            with self.assertRaisesRegex(updater.RefreshError, "cached"):
                updater.refresh_files(
                    self.outputs,
                    snapshot_fetcher=self._fetcher(cached),
                    history_fetcher=history_frame,
                    now=FIXED_NOW,
                )
        self.assertEqual(self.cache.read_bytes(), self.previous_cache)

    def test_invalid_ohlc_rolls_back_cache_and_preserves_existing_publication(self) -> None:
        invalid = history_frame()
        invalid.loc[invalid.index[1], "Low"] = 4300.0
        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            with self.assertRaisesRegex(updater.RefreshError, "OHLC"):
                updater.refresh_files(
                    self.outputs,
                    snapshot_fetcher=self._fetcher(snapshot()),
                    history_fetcher=lambda: invalid,
                    now=FIXED_NOW,
                )
        self.assertEqual(self.cache.read_bytes(), self.previous_cache)
        self.assertEqual(self.old_data.read_text(encoding="utf-8"), '{"published":"old snapshot"}\n')
        self.assertEqual(self.old_chart.read_text(encoding="utf-8"), '{"published":"old chart"}\n')

    def test_history_is_capped_at_500_latest_sessions(self) -> None:
        dates = pd.bdate_range(end="2026-12-02", periods=510)
        frame = pd.DataFrame(
            {"Open": 10.0, "High": 12.0, "Low": 9.0, "Close": 11.0}, index=dates
        )
        result = updater.validate_history(frame, now=FIXED_NOW)
        self.assertEqual(len(result["dates"]), 500)
        self.assertEqual(result["dates"][0], dates[-500].date().isoformat())

    def test_history_shorter_than_200_sessions_is_rejected(self) -> None:
        with self.assertRaisesRegex(updater.RefreshError, "450 valid"):
            updater.validate_history(history_frame().tail(449), now=FIXED_NOW)

    def test_mismatched_snapshot_price_preserves_published_files(self) -> None:
        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            with self.assertRaisesRegex(updater.RefreshError, "differs from the latest GC=F close"):
                updater.refresh_files(
                    self.outputs,
                    snapshot_fetcher=self._fetcher(snapshot() | {"current_price": 5000.0}),
                    history_fetcher=history_frame,
                    now=FIXED_NOW,
                )
        self.assertEqual(self.cache.read_bytes(), self.previous_cache)
        self.assertEqual(self.old_data.read_text(encoding="utf-8"), '{"published":"old snapshot"}\n')
        self.assertEqual(self.old_chart.read_text(encoding="utf-8"), '{"published":"old chart"}\n')

    def test_partial_replace_failure_restores_all_previous_files(self) -> None:
        from unittest.mock import patch as mock_patch

        real_replace = updater.os.replace
        calls = 0

        def fail_second_replace(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected replace failure")
            return real_replace(source, target)

        with patch.dict(os.environ, {"GOLD_X_DATA_FILE": str(self.cache)}):
            with mock_patch.object(updater.os, "replace", side_effect=fail_second_replace):
                with self.assertRaisesRegex(OSError, "injected replace failure"):
                    updater.refresh_files(
                        self.outputs,
                        snapshot_fetcher=self._fetcher(snapshot()),
                        history_fetcher=history_frame,
                        now=FIXED_NOW,
                    )
        self.assertEqual(self.cache.read_bytes(), self.previous_cache)
        self.assertEqual(self.old_data.read_text(encoding="utf-8"), '{"published":"old snapshot"}\n')
        self.assertEqual(self.old_chart.read_text(encoding="utf-8"), '{"published":"old chart"}\n')


class ChartPayloadValidationTests(unittest.TestCase):
    def payload(self) -> dict:
        dates = pd.bdate_range(end="2026-12-02", periods=450).strftime("%Y-%m-%d").tolist()
        closes = [100.0 + index for index in range(450)]
        return {
            "symbol": "GC=F",
            "source": "Yahoo Finance (yfinance)",
            "updated_at_utc": "2026-12-03T00:00:00Z",
            "dates": dates,
            "open": [value - 2 for value in closes],
            "high": [value + 5 for value in closes],
            "low": [value - 5 for value in closes],
            "close": closes,
        }

    def test_valid_chart_payload_loads_as_table(self) -> None:
        frame = market_chart.validate_chart_payload(self.payload())
        self.assertEqual(len(frame), 450)
        self.assertEqual(frame.iloc[-1]["close"], 549.0)

    def test_invalid_chart_payload_is_rejected(self) -> None:
        invalid = self.payload()
        invalid["close"][0] = float("nan")
        with self.assertRaisesRegex(market_chart.ChartDataError, "finite"):
            market_chart.validate_chart_payload(invalid)

    def test_unsorted_dates_are_rejected(self) -> None:
        invalid = self.payload()
        invalid["dates"][0], invalid["dates"][1] = invalid["dates"][1], invalid["dates"][0]
        with self.assertRaisesRegex(market_chart.ChartDataError, "ascending"):
            market_chart.validate_chart_payload(invalid)


class DataSourceMetadataTests(unittest.TestCase):
    def test_snapshot_marks_live_and_fallback_sources_per_indicator(self) -> None:
        def close_series(ticker: str, period: str = "1mo") -> pd.Series:
            if ticker == "DX-Y.NYB":
                raise ValueError("mock Yahoo failure")
            return pd.Series([100.0 + index for index in range(30)])

        with patch.object(data_fetcher, "_close_series", side_effect=close_series), patch.object(
            data_fetcher, "_fred_series", side_effect=ValueError("mock FRED failure")
        ):
            result = data_fetcher._fetch_from_sources()

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["data_quality"], "partial")
        self.assertEqual(result["data_sources"]["current_price"], "Yahoo Finance")
        self.assertIn("احتياطي ثابت", result["data_sources"]["dxy_change"])
        self.assertIn("NASDAQ", result["data_sources"]["sp500_change_5d"])


if __name__ == "__main__":
    unittest.main()
