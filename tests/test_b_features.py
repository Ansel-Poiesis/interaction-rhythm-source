"""B 功能候选：应用标签、趋势基线、回返间隔、敏感应用隐藏。"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from pathlib import Path

from db import DB
from interaction_rhythm.observations import InteractionBucket, local_now
from interaction_rhythm.runtime_paths import DATA_DIR_ENV


def _iso(value):
    return value.isoformat(timespec="seconds")


class AppLabelTests(unittest.TestCase):
    """应用自定义标签：保存、清除、榜单与详情复用。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="ir-app-label-")
        self.path = Path(self.temp_dir.name) / "tracker.db"
        self.db = DB(self.path)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def test_label_round_trip_and_clear(self):
        self.db.save_app_label("Code.exe", "写作台")
        self.assertEqual(self.db.app_label_map()["Code.exe"], "写作台")
        self.db.save_app_label("Code.exe", "")
        self.assertNotIn("Code.exe", self.db.app_label_map())

    def test_label_is_stripped_and_length_bounded(self):
        saved = self.db.save_app_label("Code.exe", "  写作台  ")
        self.assertEqual(saved["label"], "写作台")
        long_label = "长" * 200
        self.db.save_app_label("Code.exe", long_label)
        self.assertEqual(len(self.db.app_label_map()["Code.exe"]), 80)

    def test_app_chart_carries_label(self):
        now = local_now()
        self.db.add_keystrokes(5, "Code.exe")
        self.db.save_app_label("Code.exe", "写作台")
        chart = self.db.app_chart(now.strftime("%Y-%m-%d"))
        row = next((r for r in chart if r["app"] == "Code.exe"), None)
        self.assertIsNotNone(row)
        self.assertEqual(row["label"], "写作台")

    def test_analysis_uses_the_selected_day_and_preserves_midnight_boundaries(self):
        app = "Editor.exe"
        self.db.add_session(app, "", "2024-06-04T23:50:00", "2024-06-05T00:10:00")
        for timestamp, keys in [("2024-06-04T23:59:59.999999+08:00", 7), ("2024-06-05T00:00:00", 11)]:
            self.db._conn.execute(
                "INSERT INTO app_interactions (ts,app,keyboard,mouse) VALUES (?,?,?,0)",
                (timestamp, app, keys),
            )
        record = self.db.app_analysis(app, 7, "2024-06-04")
        self.assertEqual((record["date_start"], record["date_end"]), ("2024-05-29", "2024-06-04"))
        self.assertEqual(record["responses"], 7)
        self.assertEqual(record["selected_day_seconds"], 600)
        self.assertEqual(record["interaction_heatmap"][-1]["hourly"][23]["responses"], 7)
        self.assertEqual(self.db.app_analysis(app, 1, "2024-06-05")["responses"], 11)

    def test_app_detail_and_analysis_carry_label(self):
        now = local_now()
        start = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
        end = now.isoformat(timespec="seconds")
        self.db.add_session("Code.exe", "", start, end)
        self.db.save_app_label("Code.exe", "写作台")
        detail = self.db.app_detail("Code.exe", now.strftime("%Y-%m-%d"))
        self.assertEqual(detail["label"], "写作台")
        analysis = self.db.app_analysis("Code.exe", 7)
        self.assertEqual(analysis["label"], "写作台")


class TrendSummaryTests(unittest.TestCase):
    """周趋势与个人基线带。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="ir-trend-")
        self.path = Path(self.temp_dir.name) / "tracker.db"
        self.db = DB(self.path)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def _record_day(self, day, inputs=0):
        self.db.add_observation_segment("collector", "running", day, day + timedelta(hours=8))
        if inputs:
            self.db.add_interaction_bucket(InteractionBucket(
                started_at=day, ended_at=day + timedelta(seconds=1),
                app="Fixture.exe", path="", keyboard_down_count=inputs,
            ))

    def test_open_week_and_missing_zero_and_archived_days(self):
        monday = datetime(2026, 11, 16, 8).astimezone()
        for i, inputs in enumerate([10, 20, 30]):
            self._record_day(monday + timedelta(days=i), inputs)
        self._record_day(monday + timedelta(days=5), 1000)  # future date
        for i in range(1, 8):
            self._record_day(monday - timedelta(days=i))
        archive = (monday - timedelta(days=8)).date().isoformat()
        self.db._conn.execute("INSERT INTO daily_totals VALUES(?,?,?,?,?)", (archive, 20, 3, 23, archive))
        with patch("db.local_now", return_value=monday + timedelta(days=2, hours=5)):
            empty, legacy, zero, current = self.db.trend_summary(4)["weeks"]
        self.assertEqual((current["is_current"], current["elapsed_days"], current["through_date"]), (True, 3, "2026-11-18"))
        self.assertEqual((current["input_events"], current["qualified_daily_input"]), (60, 20))
        self.assertEqual((zero["qualified_days"], zero["active_days"], zero["qualified_daily_input"]), (7, 0, 0))
        self.assertEqual((legacy["observed_days"], legacy["input_events"], legacy["qualified_daily_input"]), (1, 23, None))
        self.assertEqual(legacy["avg_daily_input"], round(23 / 7, 1))
        self.assertEqual((empty["observed_days"], empty["avg_daily_input"], empty["qualified_daily_input"]), (0, None, None))

    def test_reference_uses_four_preceding_complete_qualified_weeks(self):
        monday = datetime(2026, 11, 16, 8).astimezone()
        first = monday - timedelta(weeks=5)
        for index, daily in enumerate([10, 20, 30, 40, 500]):
            for day in range(7):
                self._record_day(first + timedelta(days=7*index+day), daily)
        with patch("db.local_now", return_value=monday + timedelta(hours=10)):
            trend = self.db.trend_summary(4)
            self.assertEqual(trend["week_reference"], {
                "p25": 17.5, "p75": 32.5, "week_start": "2026-11-09",
            })
            self.assertEqual(trend["weeks"][-2]["avg_daily_input"], 500)
            self.db.add_observation_segment("collector", "degraded", first + timedelta(hours=8), first + timedelta(hours=12))
            self.assertIsNone(self.db.trend_summary(4)["week_reference"])

    def test_trend_weekly_aggregation_and_baseline_shape(self):
        now = local_now()
        base = now - timedelta(days=2)
        self.db.add_keystrokes(5, "Code.exe")
        self.db.add_mouse_events(3, "Code.exe")
        self.db.add_foreground_interval(
            "Code.exe", "", _iso(base), _iso(base + timedelta(minutes=10)), "running"
        )
        self.db.build_daily_totals()

        trend = self.db.trend_summary(8)
        self.assertEqual(len(trend["weeks"]), 8)
        self.assertIn("input", trend["baseline"])
        self.assertIn("foreground_seconds", trend["baseline"])
        last = trend["weeks"][-1]
        self.assertGreaterEqual(last["input_events"], 8)
        self.assertGreaterEqual(last["active_days"], 1)
        interval_week = (base.date() - timedelta(days=base.weekday())).isoformat()
        interval_row = next(row for row in trend["weeks"] if row["week_start"] == interval_week)
        self.assertGreater(interval_row["foreground_seconds"], 0)

    def test_trend_weeks_are_monday_aligned_and_ordered(self):
        trend = self.db.trend_summary(6)
        starts = [w["week_start"] for w in trend["weeks"]]
        self.assertEqual(starts, sorted(starts))
        # 每一周起点必须是周一
        from datetime import datetime

        for start in starts:
            self.assertEqual(datetime.fromisoformat(start).weekday(), 0)


class ReturnIntervalTests(unittest.TestCase):
    """回返间隔与应用转移的描述性统计。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="ir-return-")
        self.path = Path(self.temp_dir.name) / "tracker.db"
        self.db = DB(self.path)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def test_return_pairs_and_switch_count(self):
        now = local_now()
        base = now - timedelta(days=2)
        self.db.add_foreground_interval("AppA.exe", "", _iso(base), _iso(base + timedelta(minutes=10)), "running")
        self.db.add_foreground_interval("AppB.exe", "", _iso(base + timedelta(minutes=10)), _iso(base + timedelta(minutes=20)), "running")
        self.db.add_foreground_interval("AppA.exe", "", _iso(base + timedelta(minutes=20)), _iso(base + timedelta(minutes=30)), "running")

        result = self.db.return_interval_summary(7)
        self.assertGreaterEqual(result["switch_count"], 2)
        self.assertGreaterEqual(result["active_days"], 1)
        app_a = next(a for a in result["apps"] if a["name"] == "AppA.exe")
        self.assertEqual(app_a["returns"], 1)
        self.assertEqual(app_a["median_seconds"], 600)

    def test_gap_overlap_excludes_return_pair(self):
        now = local_now()
        base = now - timedelta(days=2)
        self.db.add_foreground_interval("AppA.exe", "", _iso(base), _iso(base + timedelta(minutes=10)), "running")
        self.db.add_foreground_interval("AppA.exe", "", _iso(base + timedelta(minutes=20)), _iso(base + timedelta(minutes=30)), "running")
        self.db.add_observation_segment(
            "collector", "unknown", _iso(base + timedelta(minutes=5)), _iso(base + timedelta(minutes=25))
        )

        result = self.db.return_interval_summary(7)
        app_a = next((a for a in result["apps"] if a["name"] == "AppA.exe"), None)
        self.assertIsNone(app_a)

    def test_short_window_bounds_days(self):
        now = local_now()
        base = now - timedelta(days=2)
        self.db.add_foreground_interval("AppA.exe", "", _iso(base), _iso(base + timedelta(minutes=10)), "running")
        result = self.db.return_interval_summary(1)
        self.assertLessEqual(result["days"], 1)


class HiddenAppsSettingsTests(unittest.TestCase):
    """敏感应用隐藏列表：持久化、去重、清洗与清空。"""

    @classmethod
    def setUpClass(cls):
        cls._previous_data_dir = os.environ.get(DATA_DIR_ENV)
        cls._tmp = tempfile.TemporaryDirectory(prefix="ir-hidden-apps-")
        os.environ[DATA_DIR_ENV] = str(Path(cls._tmp.name) / "data")
        import importlib
        import settings as settings_mod

        importlib.reload(settings_mod)
        cls._run_patches = [
            patch.object(settings_mod, "_read_run_value", return_value=""),
            patch.object(settings_mod, "_write_run_value"),
            patch.object(settings_mod, "_delete_run_value"),
        ]
        for p in cls._run_patches:
            p.start()
        cls.settings = settings_mod

    @classmethod
    def tearDownClass(cls):
        for p in reversed(getattr(cls, "_run_patches", [])):
            p.stop()
        if cls._previous_data_dir is None:
            os.environ.pop(DATA_DIR_ENV, None)
        else:
            os.environ[DATA_DIR_ENV] = cls._previous_data_dir
        cls._tmp.cleanup()

    def setUp(self):
        self.settings.save_settings({"hidden_apps": []})

    def test_hidden_apps_round_trip_with_dedup_and_trim(self):
        saved = self.settings.save_settings(
            {"hidden_apps": ["Chrome", " WeChat ", "Chrome"]}
        )
        self.assertEqual(saved["hidden_apps"], ["Chrome", "WeChat"])
        loaded = self.settings.get_settings()
        self.assertEqual(loaded["hidden_apps"], ["Chrome", "WeChat"])

    def test_hidden_apps_can_be_cleared(self):
        self.settings.save_settings({"hidden_apps": ["Chrome"]})
        self.settings.save_settings({"hidden_apps": []})
        self.assertEqual(self.settings.get_settings()["hidden_apps"], [])

    def test_hidden_apps_list_is_bounded(self):
        long_list = [f"App{i}.exe" for i in range(60)]
        saved = self.settings.save_settings({"hidden_apps": long_list})
        self.assertLessEqual(len(saved["hidden_apps"]), 50)
